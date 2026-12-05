"""Scoring candidates against what the user meant, and deciding how sure AURA is.

  name match        how much of the user's place name is in the candidate's name (and how alike the names are)
  kind match        an airport must be an aerodrome, a mall a mall... (an "Airport Bus Depot" is not the airport)
  city              a city the user named must match; candidates elsewhere are dropped (wrong-city protection)
  landmark          "near Marathahalli Bridge": the landmark in the candidate's address
  distance          closer to the user ranks higher, when their location is known
  provider order    the provider's own relevance, as a small tie-breaker

  high    one clear winner            -> confirm it
  medium  a few plausible places      -> offer up to three
  low     nothing that fits well      -> ask for a landmark / area"""
from __future__ import annotations

import difflib
import math
import re

from app.travel.location.models import Place, Target

HIGH, MEDIUM = 5.0, 2.5           # score thresholds
HIGH_MARGIN = 1.5                 # the winner must beat the runner-up by this much for "high"
SAME_PLACE_KM = 0.4               # two candidates this close are the same place listed twice

_GENERIC = {"the", "a", "an", "of", "and", "near", "in", "at", "office", "building", "place", "station", "road",
            "bengaluru", "bangalore", "india"}
_KIND_OK = {
    "airport": ("aeroway/aerodrome", "aeroway/terminal", "airport"),
    "railway_station": ("railway/station", "public_transport/station", "building/train_station", "train"),
    "metro": ("railway/station", "railway/subway_entrance", "public_transport/station", "railway/halt", "metro", "subway"),
    "mall": ("shop/mall", "shop/department_store", "building/retail", "mall", "shopping"),
    "hospital": ("amenity/hospital", "amenity/clinic", "building/hospital", "healthcare", "hospital"),
    "college": ("amenity/college", "amenity/university", "building/university", "building/college", "college",
                "university"),
    "office": ("office/", "building/office", "building/commercial", "landuse/commercial", "amenity/", "office",
               "business"),
    "building": ("building/", "landuse/commercial", "office/", "amenity/", "place/", "tourism/", "office", "business"),
}
_KIND_BAD = ("landuse/industrial", "highway/bus_stop", "amenity/bus_station")   # depots and stops pass as "airport" etc.


def tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _GENERIC and len(w) > 1]


def km(a: Place, lat: float, lng: float) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a.lat, a.lng, lat, lng))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def name_match(target: Target, p: Place) -> float:
    """0..1: how much of the user's place name the candidate carries."""
    want = tokens(target.name)
    if not want:
        return 0.0
    have = set(tokens(f"{p.name} {p.area}"))
    cover = sum(1 for w in want if w in have or any(h.startswith(w) or w.startswith(h) for h in have if len(h) > 3)) / len(want)
    ratio = difflib.SequenceMatcher(None, " ".join(want), " ".join(tokens(p.name))).ratio()
    return 0.75 * cover + 0.25 * ratio


def city_matches(city: str, p: Place) -> bool:
    c = city.lower()
    alts = {c, {"bengaluru": "bangalore", "mumbai": "bombay", "gurugram": "gurgaon", "kolkata": "calcutta",
                "chennai": "madras", "mysuru": "mysore"}.get(c, c)}
    blob = f"{p.city} {p.address}".lower()
    return any(a in blob for a in alts)


def score(target: Target, p: Place, position: int, bias: tuple[float, float] | None = None,
          kind_search: bool = False) -> float | None:
    """A score, or None when the candidate must not be offered at all."""
    kind = (p.kind or "").lower()
    if target.city and not city_matches(target.city, p):
        return None                                        # wrong city: never offered
    s = 0.0
    if target.name:
        nm = name_match(target, p)
        if nm < 0.5 and not kind_search:
            return None                                    # the name isn't really there
        s += 6 * nm
        # exactly the name said ("Prestige Tech Park", not "Prestige Tech Pacific Park"): a clear winner
        if re.sub(r"[^a-z0-9]", "", target.name.lower()) == re.sub(r"[^a-z0-9]", "", p.name.lower()):
            s += 2.0
    ok = _KIND_OK.get(target.entity_type)
    if ok:
        if any(kind.startswith(k) or k in kind for k in ok):
            s += 2.5
        elif kind_search:
            return None                                    # "airport" that isn't an aerodrome
    if any(kind.startswith(b) for b in _KIND_BAD) and target.entity_type in ("airport", "railway_station", "metro", "mall"):
        return None
    if target.city:
        s += 1.0
    if target.near:
        if all(w in f"{p.address} {p.area} {p.name}".lower() for w in tokens(target.near)):
            s += 1.5
    if bias and p.lat is not None:
        p.distance_km = km(p, *bias)
        s += max(0.0, 2.0 - p.distance_km / 15)            # nearer is better; beyond ~30 km no bonus
    elif p.distance_km is not None:
        s += max(0.0, 2.0 - p.distance_km / 15)
    s -= 0.15 * position
    return round(s, 2)


def dedupe(places: list[Place]) -> list[Place]:
    out: list[Place] = []
    for p in places:
        same = False
        for o in out:
            if p.provider == o.provider and p.provider_id and p.provider_id == o.provider_id:
                same = True
            elif p.lat is not None and o.lat is not None and km(p, o.lat, o.lng) < SAME_PLACE_KM:
                same = True
            if same:
                break
        if not same:
            out.append(p)
    return out


def rank(target: Target, places: list[Place], bias: tuple[float, float] | None = None,
         kind_search: bool = False) -> list[Place]:
    kept = []
    for i, p in enumerate(places):
        sc = score(target, p, i, bias, kind_search)
        if sc is not None:
            p.score = sc
            kept.append(p)
    kept.sort(key=lambda p: (-p.score, p.distance_km if p.distance_km is not None else math.inf))
    if target.nearest and bias:
        kept.sort(key=lambda p: p.distance_km if p.distance_km is not None else math.inf)
    return dedupe(kept)


def confidence(ranked: list[Place], target: Target) -> str:
    if not ranked:
        return "none"
    top = ranked[0].score
    second = ranked[1].score if len(ranked) > 1 else -math.inf
    # a company name alone is not one building: several offices -> always choose
    if target.entity_type in ("office", "business") and len(ranked) > 1 and not target.near and \
            len(tokens(target.name)) <= 1:
        return "medium"
    if top >= HIGH and top - second >= HIGH_MARGIN:
        return "high"
    if top >= MEDIUM:
        return "medium"
    return "low"
