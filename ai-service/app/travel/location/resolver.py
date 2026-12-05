"""From an understood destination (Target) to real places with a confidence level.

Order: current location -> saved place -> "same place as before" -> provider search (bounded: at most 3 queries,
stopping at the first confident answer; Uber Autocomplete -> Uber FullTextSearch when Uber Maps is on, else
OpenStreetMap) -> rank -> details for the places that will be offered. Logs each stage (no transcript, no user GPS)."""
from __future__ import annotations

import re

import structlog

from app.core.config import settings
from app.travel.location import places as saved_places
from app.travel.location import ranker
from app.travel.location.models import Place, Resolution, Target
from app.travel.location.providers import OSMProvider, PhotonProvider, ProviderError, UberMapsProvider

logger = structlog.get_logger()

MAX_QUERIES = 3
_osm = OSMProvider()
_photon = PhotonProvider()
_uber = UberMapsProvider()

# searched in the order that finds the real thing (live 2026-12-05: "Bengaluru airport" returns only the airport bus
# depot; "airport Bengaluru" returns Kempegowda International Airport)
_KIND_QUERY = {"airport": "airport {city}", "railway_station": "railway station {city}", "metro": "metro station {near}"}
_ASK_KIND = {
    "airport": "Tell me the city or the airport's name, like 'Bengaluru airport' or 'Mumbai airport'. Which airport?",
    "railway_station": "Tell me the station's name or the city. Which railway station?",
    "metro": "Tell me the station's name or the area. Which metro station?",
    "mall": "Tell me the mall's name or the area. Which mall?",
    "hospital": "Tell me the hospital's name or the area. Which hospital?",
    "college": "Tell me the college's name. Which college?",
}


def providers() -> list:
    """Search providers in the order to try. Uber Maps only when it is switched on and has access."""
    # Photon after Nominatim: same OpenStreetMap data, and it answers from cloud servers Nominatim refuses
    return [_uber, _osm, _photon] if _uber.enabled else [_osm, _photon]


def _generic(t: Target) -> bool:
    """The name is only the kind of place ("airport", "the mall", "metro station")."""
    words = [w for w in re.findall(r"[a-z]+", (t.name or "").lower()) if w not in ("the", "a", "an", "nearest")]
    kind_words = {"airport", "railway", "train", "station", "metro", "mall", "hospital", "college", "university",
                  "junction", "building", "office", "place"}
    return bool(words) and all(w in kind_words for w in words)


def queries(t: Target) -> list[str]:
    """At most MAX_QUERIES searches, most specific first. A city is added only when the user named one."""
    out: list[str] = []
    city = t.city
    if t.entity_type in _KIND_QUERY and _generic(t):
        if city or t.near:
            out.append(_KIND_QUERY[t.entity_type].format(city=city or t.near, near=t.near or city).strip())
            out.append(f"{city or t.near} {t.name}".strip())
    if t.name and not (_generic(t) and t.near):
        out.append(" ".join(x for x in (t.name, t.near, city) if x))
        # map data names the organisation, not "office"/"building": "Google office Bengaluru" -> "Google Bengaluru"
        core = re.sub(r"\b(?:office|offices|building|campus|headquarters|hq|premises)\b", " ", t.name, flags=re.I)
        core = re.sub(r"\s+", " ", core).strip()
        if core and core.lower() != t.name.lower():
            out.append(" ".join(x for x in (core, t.near, city) if x))
        if t.near:
            out.append(" ".join(x for x in (t.name, city) if x))
        if city and not t.near:
            out.append(t.name)                     # results are filtered to the city by the ranker anyway
    if t.near:
        out.append(" ".join(x for x in (t.near, city) if x))
        # map data often has the area, not "Marathahalli Bridge" / "Silk Board junction": try the area itself
        area = re.sub(r"\b(?:bridge|flyover|junction|circle|signal|cross|crossing|chowk|square|signals)\b", " ",
                      t.near, flags=re.I)
        area = re.sub(r"\s+", " ", area).strip()
        if area and area.lower() != t.near.lower():
            out.append(" ".join(x for x in (area, city) if x))
    out = list(dict.fromkeys(q for q in out if q))
    if t.near and len(out) > MAX_QUERIES:
        out = out[:MAX_QUERIES - 1] + out[-1:]       # keep the area fallback within the budget
    return out[:MAX_QUERIES]


async def _search(q: str, t: Target, bias) -> list[Place]:
    found: list[Place] = []
    for prov in providers():
        try:
            if prov.name == "uber":
                found = await prov.search(q, bias=bias, country=settings.location_country)
                if not found:
                    logger.info("place_search_fallback", provider="uber", to="fulltextsearch")
                    found = await prov.search(q, bias=bias, country=settings.location_country, fulltext=True)
            else:
                found = await prov.search(q, bias=bias, country=settings.location_country)
        except ProviderError as exc:
            logger.warning("place_search_failed", provider=prov.name, kind=exc.kind, detail=str(exc)[:80])
            if prov is providers()[-1]:
                raise
            continue
        logger.info("place_search", provider=prov.name, query=q, results=len(found))
        if found:
            return found
    return found


async def _details(found: list[Place]) -> list[Place]:
    out = []
    for p in found:
        if p.lat is not None:
            out.append(p)
            continue
        try:
            out.append(await (_uber if p.provider == "uber" else _photon if p.provider == "photon" else _osm).details(p))
        except ProviderError as exc:
            logger.info("place_details_failed", provider=p.provider, kind=exc.kind)   # dropped: no coordinates
    return out


async def resolve(t: Target | None, user_id: str | None = None, *, bias: tuple[float, float] | None = None) -> Resolution:
    if t is None or not (t.name or t.near or t.saved or t.previous or t.entity_type == "current_location"):
        return Resolution("none", question="Where would you like to go?")
    if t.entity_type == "current_location":
        return Resolution("high", [Place(name="current location", current=True)])

    # ---- the user's own places
    if t.saved:
        if not saved_places.enabled():
            return Resolution("low", question=f"I can't keep saved places yet, so I don't know your {t.saved}. "
                                              "Tell me its area or building name.")
        p = saved_places.saved(user_id or "", t.saved)
        if p:
            p.provider = "saved"
            logger.info("place_resolved", source="saved", nickname=t.saved)
            return Resolution("high", [p])
        return Resolution("low", question=f"I don't have your {t.saved} saved yet. Tell me its area or building name; "
                                          f"after the trip you can say 'save it as my {t.saved}'.")
    if t.previous:
        prev = saved_places.previous(user_id or "", t.previous)
        when = "yesterday" if t.previous == "yesterday" else "before"
        if not prev:
            return Resolution("low", question=f"I don't have a ride you opened {when}. Where would you like to go?")
        return Resolution("high" if len(prev) == 1 else "medium", prev[:3])

    # ---- a kind of place with nothing to pin it down
    if _generic(t) and not t.city and not t.near:
        if t.nearest and not bias:
            return Resolution("low", question=f"I can't see your location, so I can't find the nearest "
                                              f"{t.name.removeprefix('the ').strip()}. Tell me the area or its name.")
        if not bias:
            return Resolution("low", question=_ASK_KIND.get(t.entity_type, f"Tell me its name or area. Which {t.name}?"))

    # ---- search, rank, decide
    qs = queries(t)
    kind_search = _generic(t) and t.entity_type in _KIND_QUERY
    logger.info("place_resolve", name=t.name, near=t.near, city=t.city, kind=t.entity_type, queries=qs)
    best: list[Place] = []
    level = "none"
    # no building named ("the building near Marathahalli Bridge"): candidates are judged against the landmark
    landmark_only = bool(t.near) and (not t.name or (_generic(t) and not kind_search))
    rank_t = Target(raw=t.near, name=t.near, city=t.city) if landmark_only else t
    for q in qs:
        found = await _search(q, t, bias)
        ranked = ranker.rank(rank_t, found, bias, kind_search=kind_search)
        if t.entity_type == "airport" and _generic(t):
            # "the airport" means the city's passenger airport, not HAL / Jakkur / Juhu aerodromes
            intl = [p for p in ranked if "international" in p.name.lower()]
            ranked = intl or ranked
        logger.info("place_ranked", query=q, candidates=[(p.name, p.city, p.score) for p in ranked[:5]])
        level_q = ranker.confidence(ranked, t)
        if ranked and (not best or ranked[0].score > best[0].score):
            best, level = ranked, level_q
        if level_q == "high":
            break

    # "the building near Marathahalli Bridge": no building was named, so offer the landmark itself
    if not t.name or _generic(t) and t.near and not kind_search:
        if best:
            lm = (await _details(best[:1]))
            if lm:
                return Resolution("low", lm, queries=qs,
                                  question=f"I can't tell which {t.name or 'place'} near {t.near} you mean; you can "
                                           f"also tell me its name. Shall I drop you at {lm[0].spoken()}?")
        return Resolution("none", queries=qs, question=f"I couldn't find {t.near}. Can you tell me another nearby landmark?")

    if not best and t.city and t.name and qs:
        # wrong-city protection: never pick a place in another city, but say where it actually is
        elsewhere_t = Target(raw=t.raw, name=t.name, entity_type=t.entity_type, near=t.near)
        found = await _search(qs[-1] if not t.near else t.name, elsewhere_t, bias)
        elsewhere = [p for p in ranker.rank(elsewhere_t, found, bias) if p.score >= ranker.MEDIUM][:2]
        if elsewhere:
            where = elsewhere[0].city or "another city"
            return Resolution("low", elsewhere, queries=qs,
                              question=f"I found {elsewhere[0].name} in {where}, not in {t.city}. If you meant a "
                                       f"place in {t.city}, tell me its name. Do you mean the one in {where}?")
    if not best or level in ("none", "low"):
        what = " ".join(x for x in (t.name, f"near {t.near}" if t.near else "", f"in {t.city}" if t.city else "") if x)
        return Resolution("none" if not best else "low", queries=qs,
                          question=f"I couldn't identify {what}. Can you tell me a nearby landmark or the area?")
    offer = await _details(best[:1] if level == "high" else best[:3])
    if not offer:
        return Resolution("none", queries=qs, question="I found the place but couldn't get its exact location. "
                                                       "Can you tell me a nearby landmark?")
    top = offer[0]
    logger.info("place_resolved", source=top.provider, confidence=level, place_id=top.provider_id,
                lat=round(top.lat, 3), lng=round(top.lng, 3))
    return Resolution(level if len(offer) > 1 or level == "high" else "high", offer, queries=qs)
