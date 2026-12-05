"""Local rides with Uber's official deep link: "book me a cab to the airport", "take me to Manyata Tech Park",
"bhai mujhe Prestige Tech Park drop kar de", "take me to my office", "the same place as yesterday".

AURA understands the request (app/travel/location: rules + the LLM for conversational / Hinglish requests), resolves
the destination to a real place (saved places, trip history, place search, ranking, confidence), asks when unsure,
shows the trip and asks "Shall I open Uber?", and only then opens Uber with the trip filled in. The ride is booked by
the user in Uber: opening Uber is never called a booking, and AURA never quotes a fare (deep links can't carry one).

Link format (Uber docs, read 2026-11-29: developer.uber.com/docs/riders/ride-requests/tutorials/deep-links/introduction):
  universal link  https://m.uber.com/looking?drop[0]=<Location JSON>&pickup=<Location JSON>&client_id=<id>
  Location JSON   {"latitude": float, "longitude": float, "addressLine1": nickname, "addressLine2": address}
Without a pickup, Uber sets it from the phone's location, so AURA needs no location permission of its own.
Intercity cabs ("cab from Delhi to Agra") keep their own flow in ground.py."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import structlog

from app.core.config import settings
from app.travel import ground
from app.travel.location import extractor, resolver
from app.travel.location import places as saved_places
from app.travel.location.models import Place, Resolution, Target
from app.travel.location.providers import ProviderError

logger = structlog.get_logger()

__all__ = ["Place", "handle", "uber_link", "is_ride_request", "forget", "opened", "waiting"]

UBER_LOOKING = "https://m.uber.com/looking"
SESSION_S = 300

_RIDE = re.compile(r"\b(cabs?|taxis?|uber|ola|rapido|ride|auto(?:rickshaw)?|gaadi|gadi)\b", re.I)
_WANT = re.compile(r"\b(book|get|call|order|need|want|find|arrange|take|go|drop|send|chahiye|karo|kar do)\b"
                   r"|^\s*(?:an? )?(?:cab|taxi|uber|ride)\b", re.I)
# going somewhere without naming a cab: "take me to X", "drop me at X", "mujhe X jaana hai", "X drop kar de"
_GO = re.compile(r"^(?:(?:hey )?aura[, ]+)?(?:bhai[, ]+|please[, ]+)*(?:take me to|drop me (?:at|to|off at|near)|"
                 r"i (?:want|need|have) to go to|get me to)\b|\b(?:jaana|jana) hai\b|\bdrop kar(?:o| do| de| dena)?\b|"
                 r"\b(?:chhod|chod) (?:do|de|dena)\b|\ble chalo\b|\bpahuncha (?:do|de)\b", re.I)
_NOT_PLACE = re.compile(r"\b(?:website|site|web page|page|link|app|settings|screen|youtube|spotify|whatsapp|"
                        r"instagram|chat|cart|checkout)\b", re.I)
_NOT_RIDE = re.compile(r"\b(trains?|rail|bus(?:es)?|flights?|shar(?:e|ed|ing)|car ?pool|outstation|price|fare|how much|"
                       r"rent(?:al)?|self[- ]drive)\b", re.I)
_NO = re.compile(r"^\s*(no|nope|nah|cancel|stop|don'?t|do not|leave it|never ?mind|nahi|nahin|mat karo|rehne do)\b", re.I)
_YES = re.compile(r"^\s*(yes|yeah|yep|yup|sure|ok|okay|haan|ha|han|theek hai|thik hai|correct|right|that one|do it|"
                  r"go ahead|please do)\b", re.I)
_CHANGE = re.compile(r"\b(?:change|make it|instead|actually|not there|no,? to|go to)\b", re.I)
_SAVE_THIS = re.compile(rf"^(?:please )?(?:save|remember|store) (?:it|this|that|this place|that place|the place|"
                        rf"that address|this address)(?: as)? (?:my |our )?({extractor.SAVED_WORDS})\s*[.!]?$", re.I)
_SAVE_SET = re.compile(rf"^(?:please )?(?:(?:my|our) ({extractor.SAVED_WORDS}) is (?:at |in |near )?(.+)"
                       rf"|(?:set|save|change|update) (?:my |our )?({extractor.SAVED_WORDS}) (?:to|as|at) (.+))$", re.I)
_FORGET = re.compile(rf"^(?:please )?(?:forget|delete|remove) (?:my |our )?saved ?({extractor.SAVED_WORDS})\b"
                     rf"|^(?:please )?(?:forget|delete|remove) (?:my |our )?({extractor.SAVED_WORDS})(?: address| location)?\s*[.!]?$",
                     re.I)


@dataclass
class Session:
    pickup: Place | None = None
    drop: Place | None = None
    pickup_target: Target | None = None
    drop_target: Target | None = None
    stage: str = ""              # need_drop | need_pickup | choose_drop | choose_pickup | confirm | confirm_save
    choices: list[Place] = field(default_factory=list)
    save_as: str = ""            # nickname being saved (confirm_save)
    at: float = field(default_factory=time.time)


_sessions: dict[str, Session] = {}
_last_drop: dict[str, tuple[float, Place]] = {}     # the destination of the user's last opened ride ("save it as...")


@dataclass
class RideReply:
    say: str
    link: str | None = None      # set when the trip is ready (opened after the user says yes)


# ------------------------------------------------------------------------------------------------ the link
def uber_link(drop: Place, pickup: Place | None = None) -> str:
    """Uber's universal ride-request link. Raises ValueError for a place without valid coordinates."""
    if not drop.valid() or drop.current:
        raise ValueError("destination needs valid coordinates")

    def loc(p: Place) -> str:
        d = {"latitude": round(p.lat, 6), "longitude": round(p.lng, 6), "addressLine1": p.name[:80]}
        if p.address:
            d["addressLine2"] = p.address[:160]
        return quote(json.dumps(d, separators=(",", ":"), ensure_ascii=False), safe="")

    parts = []
    cid = settings.uber_client_id.strip()
    if cid:
        parts.append("client_id=" + quote(cid, safe=""))     # a public app identifier, not the secret
    if pickup is not None and not pickup.current:
        if not pickup.valid():
            raise ValueError("pickup needs valid coordinates")
        parts.append("pickup=" + loc(pickup))
    parts.append(quote("drop[0]", safe="") + "=" + loc(drop))
    return f"{UBER_LOOKING}?" + "&".join(parts)


# ------------------------------------------------------------------------------------------------ recognising rides
def is_ride_request(text: str) -> bool:
    t = text or ""
    if _NOT_RIDE.search(t):
        return False
    if re.match(r"^\s*(?:open|close|launch|start)\s+(?:the\s+)?(?:uber|ola|rapido)(?:\s+app)?\s*[.!]?\s*$", t, re.I):
        return False                            # "open Uber" just opens the app (the phone does that)
    going = bool(_GO.search(t)) and not _NOT_PLACE.search(t)
    if not going and not (_RIDE.search(t) and (_WANT.search(t) or re.search(r"\bto\b", t, re.I))):
        return False
    # "cab from Delhi to Agra" between two known cities is an outstation trip: ground.py's flow
    route = ground._route(t)
    if route and all(c.lower() in ground.STATIONS for c in route):
        return False
    return True


# ------------------------------------------------------------------------------------------------ the conversation
def _confirm(s: Session) -> RideReply:
    link = uber_link(s.drop, s.pickup if s.pickup and not s.pickup.current else None)
    s.stage = "confirm"
    pick = s.pickup.spoken() if s.pickup and not s.pickup.current else "your current location (Uber fills it in)"
    # the question comes last: people answer as soon as they hear it, and AURA listens only after it stops talking
    return RideReply(f"Your ride: pickup {pick}; destination {s.drop.spoken()}. You'll choose the ride type and see the "
                     "fare in Uber; nothing is booked until you confirm there. Shall I open Uber for this trip?", link)


def _list(places: list[Place]) -> str:
    return "; ".join(f"{i + 1}, {p.spoken()}" for i, p in enumerate(places))


async def _resolve(s: Session, which: str, target: Target, user_id: str) -> RideReply | None:
    """Resolves one end of the trip; returns the question to ask, or None when it's settled."""
    try:
        res: Resolution = await resolver.resolve(target, user_id)
    except ProviderError:
        return RideReply("I can't look up places right now, so I won't guess the address. Please try again in a bit, "
                         "or just say 'open Uber' and enter the trip there.")
    label = "destination" if which == "drop" else "pickup"
    if res.confidence == "high" and res.places:
        setattr(s, which, res.places[0])
        return None
    if res.places:                               # medium (a few candidates) or low (a landmark offered instead)
        s.stage, s.choices = f"choose_{which}", res.places[:3]
        if res.question:
            return RideReply(res.question)
        what = target.name or target.near or f"that {label}"
        return RideReply(f"I found {len(s.choices)} possible places for {what}: {_list(s.choices)}. Which one?")
    s.stage = f"need_{which}"
    return RideReply(res.question or f"Where should Uber {'drop you' if which == 'drop' else 'pick you up'}?")


async def _advance(user_id: str, s: Session) -> RideReply:
    if s.drop is None:
        if s.drop_target is None:
            s.stage = "need_drop"
            return RideReply("Where would you like to go?")
        ask = await _resolve(s, "drop", s.drop_target, user_id)
        if ask:
            return ask
    if s.pickup is None:
        if s.pickup_target is None:
            s.pickup = Place(name="current location", current=True)
        else:
            ask = await _resolve(s, "pickup", s.pickup_target, user_id)
            if ask:
                return ask
    return _confirm(s)


def _choice(text: str, n: int) -> int | None:
    """"the second one", "2", "number two"... ("one" alone is only a choice when said on its own)."""
    t = text.lower().strip(" .!?")
    ordinals = (("first", "1st", "pehla", "pehli"), ("second", "2nd", "dusra", "doosra", "dusri"), ("third", "3rd", "teesra", "tisra"))
    for i, words in enumerate(ordinals):
        if i < n and any(re.search(rf"\b{w}\b", t) for w in words):
            return i
    numbers = (("1", "one"), ("2", "two"), ("3", "three"))
    for i, words in enumerate(numbers):
        if i < n and re.fullmatch(rf"(?:number |option |no\.? )?(?:{'|'.join(words)})", t):
            return i
    return None


def _pick_by_name(text: str, choices: list[Place]) -> int | None:
    """"the Pune one", "Navi Mumbai": a choice named by a word only it has."""
    words = [w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in ("the", "one", "that", "please")]
    hits = [i for i, p in enumerate(choices) if words and all(w in p.spoken().lower() for w in words)]
    return hits[0] if len(hits) == 1 else None


async def _saving(t: str, user_id: str) -> RideReply | None:
    """'save it as my office', 'my PG is at Koramangala 5th Block', 'forget my office'."""
    m = _FORGET.match(t)
    if m:
        nick = saved_places.nickname(m.group(1) or m.group(2))
        if not saved_places.enabled():
            return RideReply("I can't keep saved places yet, so there's nothing to forget.")
        return RideReply(f"Done, I've forgotten your {nick}." if saved_places.forget(user_id, nick)
                         else f"I don't have your {nick} saved.")
    m = _SAVE_THIS.match(t)
    m2 = None if m else _SAVE_SET.match(t)
    if not (m or m2):
        return None
    if not saved_places.enabled():
        return RideReply("I can't keep saved places yet: the server has no key to encrypt them.")
    if m:
        nick = saved_places.nickname(m.group(1))
        last = _last_drop.get(user_id)
        if not last or time.time() - last[0] > 3600:
            return RideReply(f"Which place should I save as your {nick}? Say 'my {nick} is at' and the address.")
        s = Session(drop=last[1], stage="confirm_save", save_as=nick)
        _sessions[user_id] = s
        return RideReply(f"Save {last[1].spoken()} as your {nick}?")
    nick = saved_places.nickname(m2.group(1) or m2.group(3))
    where = (m2.group(2) or m2.group(4) or "").strip(" .")
    target = extractor._target(where)
    if target.entity_type == "saved":
        target = Target(raw=where, name=where)
    s = Session(stage="", save_as=nick, drop_target=target)
    _sessions[user_id] = s
    ask = await _resolve(s, "drop", target, user_id)
    if ask:
        return ask
    s.stage = "confirm_save"
    return RideReply(f"Save {s.drop.spoken()} as your {nick}?")


async def handle(text: str, user_id: str) -> RideReply | None:
    """A reply for a local ride request (or saving a place), or an answer in an ongoing one; None when the message
    isn't about a ride. A "yes" to "Shall I open Uber?" is handled by app.assistant.links (the trip link is there)."""
    now = time.time()
    s = _sessions.get(user_id)
    if s and now - s.at > SESSION_S:
        _sessions.pop(user_id, None)
        s = None
    t = (text or "").strip()
    if not t:
        return None

    if s is not None:
        s.at = now
        if _NO.match(t) and not re.search(r"\bto\b", t, re.I):
            _sessions.pop(user_id, None)
            return RideReply("Okay, I won't save it." if s.save_as else "Okay, I won't open Uber.")
        if s.stage == "confirm_save":
            if _YES.match(t) and s.drop:
                saved_places.save(user_id, s.save_as, s.drop)
                _sessions.pop(user_id, None)
                return RideReply(f"Saved. Next time just say 'take me to my {s.save_as}'.")
            _sessions.pop(user_id, None)
        # "change the destination to MG Road" / "actually, to the railway station" / a new ride request
        elif _CHANGE.search(t) or is_ride_request(t):
            ex = await extractor.extract(t)
            if ex.destination:
                s.drop, s.drop_target, s.choices = None, ex.destination, []
                if ex.pickup:
                    s.pickup, s.pickup_target = None, ex.pickup
                return await _advance(user_id, s)
        if s.stage.startswith("choose_"):
            which = s.stage.removeprefix("choose_")
            i = _choice(t, len(s.choices))
            if i is None and len(s.choices) == 1 and _YES.match(t):
                i = 0
            if i is None:
                i = _pick_by_name(t, s.choices)
            if i is None:
                return RideReply("Which one: " + _list(s.choices) + "?")
            setattr(s, which, s.choices[i])
            s.choices = []
            if s.save_as:
                s.stage = "confirm_save"
                return RideReply(f"Save {s.drop.spoken()} as your {s.save_as}?")
            return await _advance(user_id, s)
        if s.stage.startswith("need_") and len(t.split()) <= 12:
            which = s.stage.removeprefix("need_")
            target = extractor._target(re.sub(r"^(?:to|from|it'?s|it is|at|in)\s+", "", t, flags=re.I))
            if not (target.name or target.near or target.saved or target.previous or target.entity_type):
                return RideReply("Where would you like to go?" if which == "drop" else "Where should Uber pick you up?")
            if which == "drop":
                s.drop_target = target
            else:
                s.pickup_target = target
            ask = await _resolve(s, which, target, user_id)
            if ask:
                return ask
            if s.save_as:
                s.stage = "confirm_save"
                return RideReply(f"Save {s.drop.spoken()} as your {s.save_as}?")
            return await _advance(user_id, s)
        if s.stage == "confirm":
            return None                         # "yes" goes to the links handler; anything else: a new topic
        _sessions.pop(user_id, None)

    saving = await _saving(t, user_id)
    if saving is not None:
        return saving
    if not is_ride_request(t):
        return None
    ex = await extractor.extract(t)
    logger.info("ride_request", source=ex.source, words=len(t.split()),
                destination=(ex.destination.name or ex.destination.saved or ex.destination.near) if ex.destination else None,
                kind=ex.destination.entity_type if ex.destination else None,
                has_pickup=bool(ex.pickup))      # the place asked for, not the transcript
    s = Session(pickup_target=ex.pickup, drop_target=ex.destination)
    _sessions[user_id] = s
    if ex.clarification and (ex.destination is None or not (ex.destination.name or ex.destination.near)):
        s.stage = "need_drop"
        return RideReply(ex.clarification)
    return await _advance(user_id, s)


def forget(user_id: str) -> None:
    _sessions.pop(user_id, None)


def opened(user_id: str) -> None:
    """The user said yes and Uber was opened: remember the destination (trip history, 'save it as my office')."""
    s = _sessions.pop(user_id, None)
    if s and s.drop and not s.drop.current:
        _last_drop[user_id] = (time.time(), s.drop)
        try:
            saved_places.record_trip(user_id, s.drop)
        except Exception:                        # history must never break opening the ride
            logger.warning("ride_history_failed")


def waiting(user_id: str) -> bool:
    """AURA asked this user something about their ride and is waiting for the answer."""
    s = _sessions.get(user_id)
    return bool(s and s.stage and time.time() - s.at <= SESSION_S)
