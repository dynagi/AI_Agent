"""Understanding a ride request: pickup and destination, in the user's own words, cleaned.

Rules handle the common shapes ("cab to X", "from A to B", "drop me at X", "mujhe X jaana hai"). The LLM (Aura's
llm_service, JSON output validated here) handles conversational requests the rules can't split cleanly ("the building
near Marathahalli Bridge", "the Google office in Bangalore", "bhai mujhe Prestige Tech Park drop kar de"). The LLM is
told never to invent a place name and to leave the name empty when the user gave none."""
from __future__ import annotations

import asyncio
import re

import structlog
from pydantic import BaseModel, Field, ValidationError

from app.travel.location import normalizer as N
from app.travel.location.models import Extracted, Target

logger = structlog.get_logger()

LLM_TIMEOUT_S = 8.0

_TO = re.compile(r"\b(?:to|till|upto|up to|until|at|for)\s+(?:the\s+)?(.+?)(?=\s+(?:from|now|please|right now|asap|today|"
                 r"tonight|at \d)\b|[?.!,]|$)", re.I)
_FROM = re.compile(r"\bfrom\s+(?:the\s+)?(.+?)(?=\s+(?:to|till|upto|now|please|right now|asap)\b|[?.!,]|$)", re.I)
# "me Manyata Tech Park go", "me X drop" (Hinglish order: the place comes before the verb)
_HI_ORDER = re.compile(r"\bme\s+(?:the\s+)?(.+?)\s+(?:go|drop|take me)\b", re.I)
_VERB_TAIL = re.compile(r"^(?:take me|drop me|go|get me|book(?: me)?(?: an?)?(?: cab| uber| ride| taxi)?|a cab|cab|uber|ride)\b\s*",
                        re.I)
_HERE = re.compile(r"^(?:here|my (?:current )?location|current location|where i am|this place|yahan|yaha)$", re.I)
SAVED_WORDS = r"home|house|pg|flat|room|hostel|office|work|workplace|college|school|gym|parents'? (?:place|house)|" \
              r"friend'?s? (?:place|house)"
_SAVED = re.compile(rf"^(?:my |our |the )?({SAVED_WORDS})$", re.I)
_PREVIOUS = re.compile(r"\b(?:the )?same (?:place|location|address|spot)(?: as| i (?:went|visited)| we went)?(?: to)?"
                       r"(?:\s+(yesterday|last time|before|earlier|last))?\b|\bwhere i (?:went|was) (yesterday|last time)\b",
                       re.I)
_NEAR = re.compile(r"^(.*?)\s*\b(?:near|next to|beside|opposite|opp\.?|behind|close to|around)\s+(?:the\s+)?(.+)$", re.I)
_NEAREST = re.compile(r"\b(?:nearest|closest|nearby)\b", re.I)
_KIND_WORDS = [
    ("airport", r"\bairport\b"), ("railway_station", r"\b(?:railway station|train station|junction)\b"),
    ("metro", r"\bmetro(?: station)?\b"), ("mall", r"\bmall\b"), ("hospital", r"\bhospital\b"),
    ("college", r"\b(?:college|university|institute)\b"), ("office", r"\b(?:office|campus|headquarters|hq)\b"),
    ("building", r"\b(?:tech park|techpark|business park|building|tower|towers|complex|plaza|centre|center)\b"),
]
_VAGUE_NAME = re.compile(r"^(?:the )?(?:building|place|office|tower|area|spot|location|there)$", re.I)


def entity_type(name: str) -> str:
    for kind, rx in _KIND_WORDS:
        if re.search(rx, name or "", re.I):
            return kind
    return ""


def _target(raw: str) -> Target:
    """One end of the trip from the words that name it."""
    text = N.clean(raw)
    t = Target(raw=raw.strip())
    if _HERE.match(text):
        t.entity_type = "current_location"
        return t
    prev = _PREVIOUS.search(text)
    if prev:
        t.entity_type = "previous"
        t.previous = "yesterday" if "yesterday" in (prev.group(0) or "").lower() else "last"
        return t
    city, text = N.find_city(text)
    t.city = city
    sv = _SAVED.match(text.strip())
    if sv:
        t.entity_type, t.saved = "saved", re.sub(r"'", "", sv.group(1).lower()).replace("house", "home")
        t.saved = {"work": "office", "workplace": "office", "flat": "home", "room": "home"}.get(t.saved, t.saved)
        return t
    if _NEAREST.search(text):
        t.nearest = True
        text = re.sub(r"\b(?:the\s+)?(?:nearest|closest|nearby)\s+", "", text, flags=re.I)
    near = _NEAR.match(text)
    if near:
        text, t.near = near.group(1).strip(" ,"), near.group(2).strip(" ,")
    t.name = re.sub(r"^(?:the|a|an)\s+", "", text.strip(), flags=re.I)
    t.entity_type = entity_type(t.name)
    return t


def from_rules(text: str) -> Extracted:
    t = N.hinglish(text or "")
    to = _TO.search(t)
    frm = _FROM.search(t)
    dest = pick = None
    if to:
        dest = to.group(1)
        if frm and frm.start() > to.start():
            dest = t[to.start(1):frm.start()]
    elif _HI_ORDER.search(t):
        dest = _HI_ORDER.search(t).group(1)
    if frm:
        pick = frm.group(1)
    if dest:
        dest = _VERB_TAIL.sub("", N.clean(dest))
        prev = None
        while prev != dest:                       # "want to go to the building..." -> "the building..."
            prev, dest = dest, re.sub(r"^(?:(?:go|come|get|reach)\s+)?to\s+", "", dest, flags=re.I).strip()
    pick = N.clean(pick) if pick else None
    return Extracted(is_ride=True, pickup=_target(pick) if pick else None,
                     destination=_target(dest) if dest else None, source="rules")


def needs_llm(text: str, ex: Extracted) -> bool:
    """Conversational shapes the rules can't split cleanly."""
    d = ex.destination
    if d is None:
        return bool(re.search(r"\b(?:go|reach|visit|drop|jaana|jana|chhod|chod|pahunch)\w*\b", text, re.I))
    if d.entity_type in ("saved", "previous", "current_location"):
        return False
    words = len((d.name or "").split())
    return words == 0 or words > 6 or bool(_VAGUE_NAME.match(d.name or "")) and not d.near


class _LLMTarget(BaseModel):
    raw_text: str = ""
    name: str = ""
    entity_type: str = ""
    near: str = ""
    city: str = ""
    saved_place: str = ""


class _LLMOut(BaseModel):
    intent: str = "book_ride"
    pickup_is_current_location: bool = True
    pickup: _LLMTarget | None = None
    destination: _LLMTarget | None = None
    ambiguous: bool = False
    clarification: str | None = None


_PROMPT = """You read one spoken ride request (English, Hindi or Hinglish) and return JSON with exactly these keys:
{"intent": "book_ride" | "other",
 "pickup_is_current_location": true | false,
 "pickup": {"raw_text": str, "name": str, "entity_type": str, "near": str, "city": str, "saved_place": str} | null,
 "destination": {same keys} | null,
 "ambiguous": true | false,
 "clarification": a short question to ask, or null}
Rules:
- raw_text: the user's own words for that place, unchanged.
- name: the place itself without filler ("Prestige Tech Park", "Google office"). NEVER invent or complete a name the
  user did not say; if they named no specific place ("the building near the bridge"), name is "" and near is the landmark.
- entity_type: one of building, office, business, mall, hospital, college, metro, airport, railway_station, landmark,
  area, saved, "" (unknown).
- near: a landmark they said it is near, else "".
- city: only a city the user actually said (Bangalore -> Bengaluru), else "". Never guess a city.
- saved_place: "home", "office", "pg", "college", "gym" when they mean their own saved place ("my office"), else "".
- A company name is not one building: "the Google office" with no area -> ambiguous true, clarification asks which one.
- No pickup said -> pickup null and pickup_is_current_location true."""


async def from_llm(text: str) -> Extracted | None:
    from app.services.llm_service import LLMServiceError, llm_service
    try:
        data = await asyncio.wait_for(llm_service.chat_json(
            [{"role": "system", "content": _PROMPT}, {"role": "user", "content": text}],
            max_tokens=300, timeout=LLM_TIMEOUT_S, retries=0), timeout=LLM_TIMEOUT_S + 1)
        out = _LLMOut.model_validate(data)
    except (asyncio.TimeoutError, LLMServiceError, ValidationError, ValueError) as exc:
        logger.info("ride_extract_llm_failed", error=type(exc).__name__)
        return None
    if out.intent != "book_ride":
        return Extracted(is_ride=False, source="llm")

    def conv(o: _LLMTarget | None) -> Target | None:
        if o is None or not (o.name or o.near or o.saved_place or o.raw_text):
            return None
        t = Target(raw=o.raw_text or o.name, name=o.name.strip(), near=o.near.strip(),
                   entity_type=(o.entity_type or entity_type(o.name)).strip())
        city, _ = N.find_city(o.city) if o.city else ("", "")
        t.city = city or o.city.strip().title()
        if o.saved_place:
            t.entity_type, t.saved = "saved", o.saved_place.lower().strip()
        # the model must not have made the name up: every name word should be in what the user said
        said = text.lower()
        if t.name and not all(w in said for w in re.findall(r"[a-z]{3,}", t.name.lower())
                              if w not in {"office", "building", "station", "airport", "the"}):
            logger.info("ride_extract_llm_invented_name")
            t.name = ""
        return t
    return Extracted(is_ride=True, pickup=None if out.pickup_is_current_location else conv(out.pickup),
                     destination=conv(out.destination),
                     clarification=out.clarification if out.ambiguous else None, source="llm")


async def extract(text: str, *, use_llm: bool = True) -> Extracted:
    ex = from_rules(text)
    if use_llm and needs_llm(text, ex):
        llm = await from_llm(text)
        if llm is not None and llm.is_ride and (llm.destination or llm.clarification):
            # a place the rules understood exactly (saved / previous / current location) is kept
            if ex.pickup and not llm.pickup:
                llm.pickup = ex.pickup
            return llm
    return ex
