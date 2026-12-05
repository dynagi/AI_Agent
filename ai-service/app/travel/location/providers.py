"""Where place candidates come from. Each provider returns Places tagged with its own name and ids (never mixed).

  OSMProvider        OpenStreetMap Nominatim: free, at most 1 request/second, generic User-Agent (never the user).
  UberMapsProvider   Uber Maps API, exactly as documented (developer.uber.com/docs/maps, read 2026-12-05):
                       token   POST https://auth.uber.com/oauth/v2/token, form fields client_id, client_secret,
                               grant_type=client_credentials, scope=maps-apis (30-day token)
                       search  GET https://api.uber.com/maps/beta/autocomplete | /fulltextsearch
                               ?query&locale&latitude&longitude&num_results&country_code[&context=destination]
                               -> entities[i].id, entities[i].location.{name,address,categories,distanceMeters}
                               (no coordinates: those come only from Details)
                       details GET https://api.uber.com/maps/beta/details?id&locale
                               -> entity.location.{coordinate.{latitude,longitude}, address, address_components}
                     OFF unless UBER_MAPS_ENABLED=true: our Uber app is a test app without the maps-apis scope
                     (both of Uber's token servers refused it on 2026-12-05)."""
from __future__ import annotations

import asyncio
import time

import httpx
import structlog

from app.core.config import settings
from app.travel.location.models import Place

logger = structlog.get_logger()

NOMINATIM = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "AURA-assistant/1.0 (personal voice assistant)"
TIMEOUT_S = 10.0


class ProviderError(Exception):
    """kind: unavailable | unauthorized | rate_limited | bad_response"""

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


# ------------------------------------------------------------------------------------------------ OpenStreetMap
class OSMProvider:
    name = "osm"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._cache: dict[tuple, list[Place]] = {}       # place metadata only (no user location is a key part)
        self._last = 0.0

    @property
    def enabled(self) -> bool:
        return True

    async def search(self, query: str, *, bias: tuple[float, float] | None = None, country: str = "in") -> list[Place]:
        key = (query.strip().lower(), country, round(bias[0], 1) if bias else None, round(bias[1], 1) if bias else None)
        if key in self._cache:
            return list(self._cache[key])
        wait = 1.0 - (time.time() - self._last)
        if wait > 0:
            await asyncio.sleep(wait)                     # Nominatim policy: at most one request a second
        self._last = time.time()
        params = {"q": query, "format": "jsonv2", "limit": 6, "addressdetails": 1}
        if country:
            params["countrycodes"] = country
        if bias:
            lat, lng = bias                               # a ~50 km box around the user, as a preference only
            params["viewbox"] = f"{lng - 0.45},{lat + 0.45},{lng + 0.45},{lat - 0.45}"
            params["bounded"] = 0
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport,
                                         headers={"User-Agent": USER_AGENT}) as client:
                r = await client.get(NOMINATIM, params=params)
        except httpx.TimeoutException as exc:
            raise ProviderError("unavailable", "timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderError("unavailable", type(exc).__name__) from exc
        if r.status_code == 429:
            raise ProviderError("rate_limited")
        if r.status_code != 200:
            raise ProviderError("unavailable", f"HTTP {r.status_code}")
        try:
            rows = r.json()
        except ValueError as exc:
            raise ProviderError("bad_response") from exc
        places = []
        for row in rows if isinstance(rows, list) else []:
            try:
                lat, lng = float(row["lat"]), float(row["lon"])
            except (KeyError, TypeError, ValueError):
                continue                                   # no coordinates: not a usable place
            a = row.get("address") if isinstance(row.get("address"), dict) else {}
            city = a.get("city") or a.get("town") or a.get("village") or a.get("county") or a.get("state_district") or ""
            area = a.get("suburb") or a.get("neighbourhood") or a.get("quarter") or ""
            name = (row.get("name") or (row.get("display_name") or "").split(",")[0]).strip()
            p = Place(name=name or query.title(), address=row.get("display_name") or "", lat=lat, lng=lng,
                      area=area, city=city or a.get("state") or "",
                      kind=f"{row.get('category') or ''}/{row.get('type') or ''}",
                      provider="osm", provider_id=str(row.get("place_id") or ""))
            if p.valid():
                places.append(p)
        self._cache[key] = places
        return list(places)

    async def details(self, place: Place) -> Place:
        return place                                       # OSM results already carry coordinates


# ------------------------------------------------------------------------------------------------ Photon (fallback)
class PhotonProvider:
    """Photon (photon.komoot.io): the same OpenStreetMap data, used when Nominatim refuses. Seen 2026-12-05: Nominatim
    answers from a laptop but refuses AURA's Render server; Photon answers both. GeoJSON: features[].geometry
    .coordinates [lon, lat] and properties {name, osm_key, osm_value, city, district, county, countrycode}."""
    name = "photon"
    URL = "https://photon.komoot.io/api/"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._cache: dict[tuple, list[Place]] = {}
        self._last = 0.0

    @property
    def enabled(self) -> bool:
        return True

    async def search(self, query: str, *, bias: tuple[float, float] | None = None, country: str = "in") -> list[Place]:
        key = (query.strip().lower(), country, round(bias[0], 1) if bias else None, round(bias[1], 1) if bias else None)
        if key in self._cache:
            return list(self._cache[key])
        wait = 1.0 - (time.time() - self._last)
        if wait > 0:
            await asyncio.sleep(wait)                     # a free public service: at most one request a second
        self._last = time.time()
        params: dict = {"q": query, "limit": 8, "lang": "en"}
        if bias:
            params["lat"], params["lon"] = bias
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport,
                                         headers={"User-Agent": USER_AGENT}) as client:
                r = await client.get(self.URL, params=params)
        except httpx.TimeoutException as exc:
            raise ProviderError("unavailable", "timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderError("unavailable", type(exc).__name__) from exc
        if r.status_code == 429:
            raise ProviderError("rate_limited")
        if r.status_code != 200:
            raise ProviderError("unavailable", f"HTTP {r.status_code}")
        try:
            features = (r.json() or {}).get("features") or []
        except (ValueError, AttributeError) as exc:
            raise ProviderError("bad_response") from exc
        places = []
        for f in features:
            props = f.get("properties") or {} if isinstance(f, dict) else {}
            coords = ((f.get("geometry") or {}).get("coordinates") or []) if isinstance(f, dict) else []
            if country and (props.get("countrycode") or "").lower() != country.lower():
                continue                                   # Photon has no country filter: drop other countries here
            try:
                lng, lat = float(coords[0]), float(coords[1])
            except (IndexError, TypeError, ValueError):
                continue
            name = (props.get("name") or props.get("street") or "").strip()
            if not name:
                continue
            city = props.get("city") or props.get("county") or props.get("state") or ""
            area = props.get("district") or props.get("locality") or ""
            address = ", ".join(x for x in (name, props.get("street"), area, city, props.get("state"),
                                            props.get("country")) if x)
            p = Place(name=name, address=address, lat=lat, lng=lng, area=area, city=city,
                      kind=f"{props.get('osm_key') or ''}/{props.get('osm_value') or ''}",
                      provider="photon", provider_id=f"{props.get('osm_type', '')}{props.get('osm_id', '')}")
            if p.valid():
                places.append(p)
        self._cache[key] = places
        return list(places)

    async def details(self, place: Place) -> Place:
        return place


# ------------------------------------------------------------------------------------------------ Uber Maps
class UberMapsProvider:
    name = "uber"
    TOKEN_URL = "https://auth.uber.com/oauth/v2/token"
    API = "https://api.uber.com/maps/beta"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._token: tuple[str, float] | None = None       # (token, expires at)

    @property
    def enabled(self) -> bool:
        return bool(settings.uber_maps_enabled and settings.uber_client_id.strip() and settings.uber_client_secret.strip())

    async def _bearer(self, client: httpx.AsyncClient) -> str:
        if self._token and time.time() < self._token[1] - 3600:
            return self._token[0]
        form = {"client_id": settings.uber_client_id.strip(), "client_secret": settings.uber_client_secret.strip(),
                "grant_type": "client_credentials", "scope": "maps-apis"}
        try:
            r = await client.post(self.TOKEN_URL, data=form)          # form-encoded: Uber refuses JSON here
        except httpx.HTTPError as exc:
            raise ProviderError("unavailable", type(exc).__name__) from exc
        if r.status_code != 200:
            raise ProviderError("unauthorized", f"token HTTP {r.status_code}")   # never the secret
        d = r.json() if r.content else {}
        tok = d.get("access_token")
        if not tok:
            raise ProviderError("unauthorized", "no access_token")
        self._token = (tok, time.time() + float(d.get("expires_in") or 2592000))
        return tok

    async def _get(self, path: str, params: dict) -> dict:
        async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
            tok = await self._bearer(client)
            for attempt in range(2):                                   # one retry for a transient failure
                try:
                    r = await client.get(f"{self.API}/{path}", params=params,
                                         headers={"Authorization": f"Bearer {tok}"})
                except httpx.TimeoutException as exc:
                    if attempt:
                        raise ProviderError("unavailable", "timeout") from exc
                    continue
                except httpx.HTTPError as exc:
                    raise ProviderError("unavailable", type(exc).__name__) from exc
                if r.status_code == 401:
                    self._token = None
                    raise ProviderError("unauthorized", "HTTP 401")
                if r.status_code == 429:
                    raise ProviderError("rate_limited")
                if r.status_code == 404:
                    return {}
                if r.status_code >= 500 and not attempt:
                    continue
                if r.status_code != 200:
                    raise ProviderError("unavailable", f"HTTP {r.status_code}")
                try:
                    return r.json()
                except ValueError as exc:
                    raise ProviderError("bad_response") from exc
        raise ProviderError("unavailable")

    @staticmethod
    def _entities(data: dict) -> list[Place]:
        rows = data.get("entities")
        if rows is None:
            rows = data.get("addresses")                  # the docs' table names this key; the example uses entities
        out = []
        for e in rows if isinstance(rows, list) else []:
            loc = e.get("location") if isinstance(e, dict) else None
            if not isinstance(loc, dict) or not e.get("id") or not (loc.get("name") or loc.get("address")):
                continue
            cats = loc.get("categories")
            dist = loc.get("distanceMeters")
            out.append(Place(name=(loc.get("name") or loc.get("address", "").split(",")[0]).strip(),
                             address=loc.get("address") or "", provider="uber", provider_id=str(e["id"]),
                             kind=",".join(cats) if isinstance(cats, list) else str(cats or ""),
                             distance_km=dist / 1000 if isinstance(dist, (int, float)) else None))
        return out

    async def search(self, query: str, *, bias: tuple[float, float] | None = None, country: str = "in",
                     fulltext: bool = False) -> list[Place]:
        params: dict = {"query": query, "locale": "en", "num_results": 5}
        if country:
            params["country_code"] = country.upper()
        if bias:
            params["latitude"], params["longitude"] = bias
        if not fulltext:
            params["context"] = "destination"
        return self._entities(await self._get("fulltextsearch" if fulltext else "autocomplete", params))

    async def details(self, place: Place) -> Place:
        if place.provider != "uber" or not place.provider_id:
            raise ProviderError("bad_response", "not an Uber place id")
        data = await self._get("details", {"id": place.provider_id, "locale": "en"})
        loc = ((data.get("entity") or {}).get("location") or {}) if isinstance(data, dict) else {}
        coord = loc.get("coordinate") or {}
        try:
            lat, lng = float(coord["latitude"]), float(coord["longitude"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError("bad_response", "details without coordinates") from exc
        city = next((c.get("name", "") for c in loc.get("address_components") or []
                     if isinstance(c, dict) and c.get("type") == "CITY"), "")
        out = Place(name=place.name or loc.get("name") or "", address=loc.get("address") or place.address,
                    lat=lat, lng=lng, city=city, kind=place.kind, provider="uber", provider_id=place.provider_id,
                    distance_km=place.distance_km)
        if not out.valid():
            raise ProviderError("bad_response", "invalid coordinates")
        return out
