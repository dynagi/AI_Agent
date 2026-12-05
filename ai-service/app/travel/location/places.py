"""The user's own places: nicknames they approved ("office", "pg", "home") and the destinations of rides they opened.

Stored per AURA user, encrypted (Fernet; key from PLACES_SECRET, else SWIGGY_TOKEN_SECRET) in app/data/places/, which
data_sync backs up to the private Supabase bucket: the existing storage, no new database. Without a secret the feature
is off and AURA says so instead of keeping addresses in the clear.

  saved   one place per nickname; saving again replaces it only after the user confirms
  history the last 30 days of opened rides, for "the same place as yesterday / last time" """
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import structlog
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings
from app.travel.location.models import Place

logger = structlog.get_logger()

DATA = Path(__file__).resolve().parents[2] / "data" / "places"
HISTORY_DAYS = 30
_lock = threading.Lock()
IST = timezone(timedelta(hours=5, minutes=30))

NICKNAMES = {"home", "office", "pg", "college", "school", "gym", "hostel", "parents place", "friends place"}


def _secret() -> str:
    return (settings.places_secret or settings.swiggy_token_secret or "").strip()


def enabled() -> bool:
    return bool(_secret())


def _fernet() -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("places:" + _secret()).encode()).digest()))


def _file(user_id: str) -> Path:
    return DATA / (hashlib.sha256(user_id.encode()).hexdigest()[:32] + ".enc")


def _read(user_id: str) -> dict:
    f = _file(user_id)
    if not f.exists():
        return {"saved": {}, "history": []}
    try:
        return json.loads(_fernet().decrypt(f.read_bytes()))
    except (InvalidToken, ValueError):
        logger.warning("places_store_unreadable")
        return {"saved": {}, "history": []}


def _write(user_id: str, data: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = _file(user_id).with_suffix(".tmp")
    tmp.write_bytes(_fernet().encrypt(json.dumps(data).encode()))
    tmp.replace(_file(user_id))


def _to_dict(p: Place) -> dict:
    return {"name": p.name, "address": p.address, "lat": p.lat, "lng": p.lng, "city": p.city, "area": p.area,
            "kind": p.kind, "provider": p.provider, "provider_id": p.provider_id}


def _from_dict(d: dict) -> Place:
    return Place(name=d.get("name", ""), address=d.get("address", ""), lat=d.get("lat"), lng=d.get("lng"),
                 city=d.get("city", ""), area=d.get("area", ""), kind=d.get("kind", ""),
                 provider=d.get("provider", "saved"), provider_id=d.get("provider_id", ""))


def nickname(word: str) -> str:
    w = (word or "").lower().replace("'", "").strip()
    w = {"work": "office", "workplace": "office", "house": "home", "flat": "home", "room": "home",
         "parents house": "parents place", "friends house": "friends place", "friend place": "friends place"}.get(w, w)
    return w


def saved(user_id: str, nick: str) -> Place | None:
    if not enabled() or not user_id:
        return None
    with _lock:
        d = _read(user_id).get("saved", {}).get(nickname(nick))
    return _from_dict(d) if d else None


def all_saved(user_id: str) -> dict[str, Place]:
    if not enabled() or not user_id:
        return {}
    with _lock:
        return {k: _from_dict(v) for k, v in _read(user_id).get("saved", {}).items()}


def save(user_id: str, nick: str, place: Place) -> None:
    if not enabled():
        raise RuntimeError("saved places are off (no PLACES_SECRET / SWIGGY_TOKEN_SECRET)")
    with _lock:
        data = _read(user_id)
        data.setdefault("saved", {})[nickname(nick)] = {**_to_dict(place), "saved_at": int(time.time())}
        _write(user_id, data)
    logger.info("place_saved", nickname=nickname(nick))       # never the address


def forget(user_id: str, nick: str) -> bool:
    if not enabled():
        return False
    with _lock:
        data = _read(user_id)
        had = data.get("saved", {}).pop(nickname(nick), None) is not None
        if had:
            _write(user_id, data)
    return had


def record_trip(user_id: str, place: Place) -> None:
    """A ride the user opened in Uber: remembered for "the same place as yesterday" (30 days)."""
    if not enabled() or not user_id or not place.valid() or place.current:
        return
    with _lock:
        data = _read(user_id)
        cutoff = time.time() - HISTORY_DAYS * 86400
        hist = [h for h in data.get("history", []) if h.get("at", 0) >= cutoff]
        hist.append({**_to_dict(place), "at": int(time.time())})
        data["history"] = hist[-100:]
        _write(user_id, data)


def previous(user_id: str, when: str) -> list[Place]:
    """Destinations of opened rides: "yesterday" (that calendar day, IST) or "last" (most recent first)."""
    if not enabled() or not user_id:
        return []
    with _lock:
        hist = _read(user_id).get("history", [])
    hist = sorted(hist, key=lambda h: -h.get("at", 0))
    if when == "yesterday":
        y = (datetime.now(IST) - timedelta(days=1)).date()
        hist = [h for h in hist if datetime.fromtimestamp(h.get("at", 0), IST).date() == y]
    out: list[Place] = []
    for h in hist:
        p = _from_dict(h)
        if not any(abs((o.lat or 0) - (p.lat or 0)) < 0.002 and abs((o.lng or 0) - (p.lng or 0)) < 0.002 for o in out):
            out.append(p)
    return out
