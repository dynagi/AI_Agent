"""Local rides with Uber's official deep link: "book me a cab to the airport", "get me an Uber from Koramangala to MG
Road". AURA works out pickup and destination, asks when something is missing or unclear, shows the trip and asks
"Shall I open Uber?", and only then opens Uber with the trip filled in. The ride is booked by the user in Uber:
opening Uber is never called a booking, and AURA never sees or quotes a fare (deep links can't carry one).

Link format (Uber docs, read 2026-11-29: developer.uber.com/docs/riders/ride-requests/tutorials/deep-links/introduction):
  universal link  https://m.uber.com/looking?drop[0]=<Location JSON>&pickup=<Location JSON>&client_id=<id>
  Location JSON   {"latitude": float, "longitude": float, "addressLine1": nickname, "addressLine2": address}
Universal links open the Uber app when it is installed; otherwise Android sends the user to the Play Store or Uber's
mobile web (Uber's documented behaviour). Without a pickup, Uber sets it from the phone's location, so AURA needs no
location permission of its own. The Uber API (booking, fares, tracking) stays off: our app has no access to it.

Coordinates come from OpenStreetMap's Nominatim geocoder (free; at most one request a second; a generic User-Agent
that identifies the app, never the user). Intercity cabs ("cab from Delhi to Agra") keep their own flow in ground.py."""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx
import structlog

from app.core.config import settings
from app.travel import ground

logger = structlog.get_logger()

UBER_LOOKING = "https://m.uber.com/looking"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "AURA-assistant/1.0 (personal voice assistant)"
SESSION_S = 300
AMBIGUOUS_KM = 25          # two matches farther apart than this are different places: ask which

_RIDE = re.compile(r"\b(cabs?|taxis?|uber|ola|rapido|ride|auto(?:rickshaw)?)\b", re.I)
_WANT = re.compile(r"\b(book|get|call|order|need|want|find|arrange|take|go|drop|send)\b|^\s*(?:an? )?(?:cab|taxi|uber|ride)\b", re.I)
_NOT_RIDE = re.compile(r"\b(trains?|rail|bus(?:es)?|flights?|shar(?:e|ed|ing)|car ?pool|outstation|price|fare|how much|"
                       r"rent(?:al)?|self[- ]drive)\b", re.I)
_TO = re.compile(r"\bto\s+(?:the\s+)?(.+?)(?=\s+(?:from|now|please|right now|asap|today|tonight|at \d)\b|[?.!,]|$)", re.I)
_FROM = re.compile(r"\bfrom\s+(?:the\s+)?(.+?)(?=\s+(?:to|now|please|right now|asap)\b|[?.!,]|$)", re.I)
_HERE = re.compile(r"^(?:here|my (?:current )?location|current location|where i am|my place now|this place|yahan|yaha)$", re.I)
# places only the user knows: AURA has no saved addresses, so it asks instead of guessing
_PERSONAL = re.compile(r"^(?:my |our )?(?:pg|home|house|flat|room|hostel|office|work|workplace|college|school|gym|"
                       r"friend'?s? (?:place|house)|ghar|daftar)$", re.I)
# a kind of place, not a place: "the airport" could be any city's
_GENERIC = re.compile(r"^(?:the )?(?:airport|railway station|station|bus stand|bus station|metro station|mall|hospital|"
                      r"market|city centre|city center|stadium|university)$", re.I)
_NO = re.compile(r"^\s*(no|nope|nah|cancel|stop|don'?t|do not|leave it|never ?mind|nahi|nahin|mat karo|rehne do)\b", re.I)
_CHANGE = re.compile(r"\b(?:change|make it|instead|actually|not there|no,? to|go to)\b", re.I)


@dataclass
class Place:
    name: str                    # spoken name ("Kempegowda International Airport")
    address: str = ""            # display address
    lat: float | None = None
    lng: float | None = None
    current: bool = False        # the phone's current location (Uber fills it in)
    area: str = ""               # locality, for telling places apart ("Ashok Nagar")
    city: str = ""               # always said, so "MG Road" is never ambiguous ("Bengaluru")
    kind: str = ""               # OpenStreetMap category/type, e.g. "aeroway/aerodrome"

    def valid(self) -> bool:
        return self.current or (self.lat is not None and self.lng is not None and math.isfinite(self.lat)
                                and math.isfinite(self.lng) and -90 <= self.lat <= 90 and -180 <= self.lng <= 180
                                and not (self.lat == 0 and self.lng == 0))

    def spoken(self) -> str:
        if self.current:
            return "your current location"
        bits = [b for b in (self.area, self.city) if b and b.lower() not in self.name.lower()]
        if not bits:   # no address details: the first parts of the display address
            bits = [b.strip() for b in self.address.split(",")[1:3] if b.strip() and b.strip().lower() not in self.name.lower()]
        return ", ".join([self.name] + list(dict.fromkeys(bits)))


@dataclass
class Session:
    pickup: Place | None = None
    drop: Place | None = None
    pickup_text: str | None = None
    drop_text: str | None = None
    stage: str = ""              # need_drop | need_pickup | choose_drop | choose_pickup | confirm
    choices: list[Place] = field(default_factory=list)
    at: float = field(default_factory=time.time)


_sessions: dict[str, Session] = {}


@dataclass
class RideReply:
    say: str
    link: str | None = None      # set when the trip is ready (opened after the user says yes)


# ------------------------------------------------------------------------------------------------ geocoding
_geo_cache: dict[str, list[Place]] = {}
_last_call = 0.0


async def geocode(query: str, *, transport: httpx.AsyncBaseTransport | None = None) -> list[Place]:
    """Up to 5 matches in India. [] when nothing matched; raises httpx errors when the geocoder can't be reached."""
    global _last_call
    key = query.strip().lower()
    if key in _geo_cache:
        return _geo_cache[key]
    wait = 1.0 - (time.time() - _last_call)
    if wait > 0:
        await asyncio.sleep(wait)              # Nominatim policy: at most one request a second
    _last_call = time.time()
    async with httpx.AsyncClient(timeout=10, transport=transport, headers={"User-Agent": USER_AGENT}) as client:
        r = await client.get(NOMINATIM, params={"q": query, "format": "jsonv2", "countrycodes": "in", "limit": 5,
                                              "addressdetails": 1})
        r.raise_for_status()
        rows = r.json() if isinstance(r.json(), list) else []
    places = []
    for row in rows:
        try:
            lat, lng = float(row["lat"]), float(row["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        name = (row.get("name") or (row.get("display_name") or "").split(",")[0]).strip()
        a = row.get("address") if isinstance(row.get("address"), dict) else {}
        city = a.get("city") or a.get("town") or a.get("village") or a.get("county") or a.get("state_district") or ""
        area = a.get("suburb") or a.get("neighbourhood") or a.get("quarter") or ""
        p = Place(name=name or query.title(), address=row.get("display_name") or "", lat=lat, lng=lng,
                  area=area, city=city or a.get("state") or "",
                  kind=f"{row.get('category') or ''}/{row.get('type') or ''}")
        if p.valid():
            places.append(p)
    _geo_cache[key] = places
    return places


# A kind of place said with a city ("Bengaluru airport"): searched in the order that finds the real thing, and only
# places of that kind kept. Seen live 2026-12-05: "Bengaluru airport" and "Delhi airport" return only "... Airport Bus
# Depot" (an industrial area), while "airport Bengaluru" returns Kempegowda International Airport.
_KINDS = [
    (re.compile(r"\b(?:international )?airport\b", re.I), "airport", {"aeroway/aerodrome", "aeroway/terminal"}),
    (re.compile(r"\b(?:railway station|train station|junction)\b", re.I), "railway station",
     {"railway/station", "public_transport/station", "building/train_station"}),
]


async def _lookup(text: str, transport=None) -> list[Place]:
    for rx, word, kinds in _KINDS:
        if rx.search(text):
            city = re.sub(r"\s+", " ", rx.sub(" ", text)).strip(" ,")
            queries = [f"{word} {city}", f"{city} international {word}" if word == "airport" else f"{city} {word}", text]
            for q in dict.fromkeys(q.strip() for q in queries if q.strip()):
                places = [p for p in await geocode(q, transport=transport) if p.kind in kinds]
                if places:
                    if word == "airport":   # an international airport over small aerodromes (HAL, Jakkur, Juhu)
                        intl = [p for p in places if "international" in p.name.lower()]
                        places = intl or places
                    return places
            return []                         # only depots or nothing: never offer a wrong place
    return await geocode(text, transport=transport)


def _km(a: Place, b: Place) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a.lat, a.lng, b.lat, b.lng))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def distinct(places: list[Place]) -> list[Place]:
    """Matches that are really different places (the same place listed twice is one)."""
    out: list[Place] = []
    for p in places:
        # two airports are different places even close together (Mumbai and Navi Mumbai: ~24 km apart)
        apart = 5 if p.kind.startswith("aeroway/") else AMBIGUOUS_KM
        if all(_km(p, o) > apart for o in out):
            out.append(p)
    return out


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


# ------------------------------------------------------------------------------------------------ reading requests
def _clean(place: str) -> str:
    p = re.sub(r"\b(?:please|now|asap|right now|for me|jaldi|abhi)\b", " ", place, flags=re.I)
    p = re.sub(r"\b(?:on|via|with|using|in)\s+(?:uber|ola|rapido)\b", " ", p, flags=re.I)
    p = re.sub(r"\b(?:uber|ola|rapido|cab|taxi)\b", " ", p, flags=re.I)
    return re.sub(r"\s+", " ", p).strip(" .?!,")


def is_ride_request(text: str) -> bool:
    t = text or ""
    if not _RIDE.search(t) or _NOT_RIDE.search(t):
        return False
    if re.match(r"^\s*(?:open|close|launch|start)\s+(?:the\s+)?(?:uber|ola|rapido)(?:\s+app)?\s*[.!]?\s*$", t, re.I):
        return False                            # "open Uber" just opens the app (the phone does that)
    if not (_WANT.search(t) or _TO.search(t)):
        return False
    # "cab from Delhi to Agra" between two known cities is an outstation trip: ground.py's flow
    route = ground._route(t)
    if route and all(c.lower() in ground.STATIONS for c in route):
        return False
    return True


def parse(text: str) -> tuple[str | None, str | None]:
    """(pickup text, destination text); None where not said."""
    to = _TO.search(text)
    frm = _FROM.search(text)
    drop = _clean(to.group(1)) if to else None
    pick = _clean(frm.group(1)) if frm else None
    if drop and frm and frm.start() > to.start():       # "to X from Y": the "to" capture stops at "from"
        drop = _clean(text[to.start(1):frm.start()].strip())
    return pick or None, drop or None


# ------------------------------------------------------------------------------------------------ the conversation
def _confirm(s: Session) -> RideReply:
    link = uber_link(s.drop, s.pickup if s.pickup and not s.pickup.current else None)
    s.stage = "confirm"
    pick = s.pickup.spoken() if s.pickup else "your current location (Uber fills it in)"
    return RideReply(f"Your ride: pickup {pick}; destination {s.drop.spoken()}. Shall I open Uber for this trip? "
                     "You'll choose the ride type and see the fare there; nothing is booked until you confirm in Uber.",
                     link)


async def _resolve(s: Session, which: str, text: str, transport=None) -> RideReply | None:
    """Resolves s.pickup_text / s.drop_text into a Place, or returns the question to ask."""
    if which == "pickup" and _HERE.match(text):
        s.pickup = Place(name="current location", current=True)
        return None
    if _PERSONAL.match(text):
        s.stage = f"need_{which}"
        label = "pickup" if which == "pickup" else "destination"
        return RideReply(f"I don't have your {text.lower().removeprefix('my ').strip()} saved. What's the area or "
                         f"address for the {label}? For example, 'Koramangala 5th Block, Bengaluru'.")
    if _GENERIC.match(text):
        s.stage = f"need_{which}"
        kind = re.sub(r"^the ", "", text.lower())
        return RideReply(f"Which {kind}? Tell me the city or its name, like 'Bengaluru airport' or 'Mumbai airport'.")
    try:
        found = distinct(await _lookup(text, transport))
    except httpx.HTTPError:
        return RideReply("I can't look up places right now, so I won't guess the address. Please try again in a bit, "
                         "or just say 'open Uber' and enter the trip there.")
    if not found:
        s.stage = f"need_{which}"
        return RideReply(f"I couldn't find '{text}'. Say the area or a landmark with the city, like 'MG Road, Bengaluru'.")
    if len(found) > 1:
        s.stage = f"choose_{which}"
        s.choices = found[:3]
        opts = "; ".join(f"{i + 1}, {p.spoken()}" for i, p in enumerate(s.choices))
        return RideReply(f"I found more than one {text}: {opts}. Which one?")
    setattr(s, which, found[0])
    return None


async def _advance(user_id: str, s: Session, transport=None) -> RideReply:
    if s.drop is None:
        if not s.drop_text:
            s.stage = "need_drop"
            return RideReply("Where would you like to go?")
        ask = await _resolve(s, "drop", s.drop_text, transport)
        if ask:
            return ask
    if s.pickup is None:
        if not s.pickup_text:
            s.pickup = Place(name="current location", current=True)
        else:
            ask = await _resolve(s, "pickup", s.pickup_text, transport)
            if ask:
                return ask
    return _confirm(s)


def _choice(text: str, n: int) -> int | None:
    """"the second one", "2", "number two", "Pune one"... ("one" alone is only a choice when said on its own)."""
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


async def handle(text: str, user_id: str, *, transport: httpx.AsyncBaseTransport | None = None) -> RideReply | None:
    """A reply for a local ride request or an answer in an ongoing one; None when the message isn't about a ride.
    A "yes" to "Shall I open Uber?" is handled by app.assistant.links (the trip link is remembered there)."""
    now = time.time()
    s = _sessions.get(user_id)
    if s and now - s.at > SESSION_S:
        _sessions.pop(user_id, None)
        s = None
    t = (text or "").strip()

    if s is not None:
        s.at = now
        if _NO.match(t) and not _TO.search(t):
            _sessions.pop(user_id, None)
            return RideReply("Okay, I won't open Uber.")
        # "change the destination to MG Road" / "actually, to the railway station" / a new ride request
        if _CHANGE.search(t) or is_ride_request(t):
            pick, drop = parse(t)
            if drop:
                s.drop, s.drop_text, s.choices = None, drop, []
                if pick:
                    s.pickup, s.pickup_text = None, pick
                return await _advance(user_id, s, transport)
        if s.stage.startswith("choose_"):
            which = s.stage.removeprefix("choose_")
            i = _choice(t, len(s.choices))
            if i is None:
                return RideReply("Which one: " + "; ".join(f"{k + 1}, {p.spoken()}" for k, p in enumerate(s.choices)) + "?")
            setattr(s, which, s.choices[i])
            s.choices = []
            return await _advance(user_id, s, transport)
        if s.stage.startswith("need_") and len(t.split()) <= 10:
            which = s.stage.removeprefix("need_")
            place = _clean(re.sub(r"^(?:to|from|it'?s|it is|at|in)\s+", "", t, flags=re.I))
            if not place:
                return RideReply("Where would you like to go?" if which == "drop" else "Where should Uber pick you up?")
            if which == "drop":
                s.drop_text = place
            else:
                s.pickup_text = place
            ask = await _resolve(s, which, place, transport)
            return ask or await _advance(user_id, s, transport)
        if s.stage == "confirm":
            return None                         # "yes" goes to the links handler; anything else: a new topic
        _sessions.pop(user_id, None)

    if not is_ride_request(t):
        return None
    pick, drop = parse(t)
    s = Session(pickup_text=pick, drop_text=drop)
    _sessions[user_id] = s
    logger.info("ride_request", has_pickup=bool(pick), has_drop=bool(drop))   # no place names logged
    return await _advance(user_id, s, transport)


def forget(user_id: str) -> None:
    _sessions.pop(user_id, None)


def waiting(user_id: str) -> bool:
    """AURA asked this user something about their ride and is waiting for the answer."""
    s = _sessions.get(user_id)
    return bool(s and s.stage and time.time() - s.at <= SESSION_S)
