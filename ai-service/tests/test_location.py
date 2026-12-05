"""Location engine units: the Uber Maps adapter (mocked to Uber's documented shapes), provider fallback, the LLM
extractor (mocked), Hinglish normalisation and ranking. No network, no rides."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from app.core.config import settings
from app.travel.location import extractor, normalizer, providers, ranker, resolver
from app.travel.location.models import Place, Target

SECRET = "uber-secret-XYZ"


def run(c):
    return asyncio.run(c)


@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    monkeypatch.setattr(settings, "uber_client_id", "cid")
    monkeypatch.setattr(settings, "uber_client_secret", SECRET)
    monkeypatch.setattr(settings, "uber_maps_enabled", True)
    monkeypatch.setattr(settings, "location_country", "in")

    async def no_sleep(_):
        return None
    monkeypatch.setattr(providers.asyncio, "sleep", no_sleep)


class FakeUber:
    """Uber's token + Maps endpoints with the documented response shapes."""

    def __init__(self, *, token_status=200, autocomplete=None, fulltext=None, details=None, timeout_paths=()):
        self.seen: list[httpx.Request] = []
        self.token_status, self.ac, self.ft, self.det = token_status, autocomplete, fulltext, details or {}
        self.timeout_paths = timeout_paths

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        path = request.url.path
        if any(path.endswith(p) for p in self.timeout_paths):
            raise httpx.ReadTimeout("slow", request=request)
        if path == "/oauth/v2/token":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_client"})
            return httpx.Response(200, json={"access_token": "tok", "token_type": "Bearer", "expires_in": 2592000,
                                             "scope": "maps-apis"})
        if path.endswith("/autocomplete"):
            return httpx.Response(200, json={"entities": self.ac or []})
        if path.endswith("/fulltextsearch"):
            return httpx.Response(200, json={"entities": self.ft or []})
        if path.endswith("/details"):
            pid = request.url.params["id"]
            return httpx.Response(200, json=self.det.get(pid, {}))
        return httpx.Response(404)


def entity(pid, name, address, cats=("office",), dist=None):
    loc = {"name": name, "address": address, "locale": "en", "categories": list(cats)}
    if dist is not None:
        loc["distanceMeters"] = dist
    return {"id": pid, "location": loc}


def details(pid, lat, lng, city="Bengaluru"):
    return {pid: {"entity": {"id": pid, "location": {"address": "addr", "coordinate": {"latitude": lat, "longitude": lng},
                                                    "address_components": [{"name": city, "type": "CITY"}]}}}}


def use(monkeypatch, fake: FakeUber, osm_rows=None):
    monkeypatch.setattr(resolver, "_uber", providers.UberMapsProvider(httpx.MockTransport(fake)))
    osm_seen = []

    def osm(request):
        osm_seen.append(request.url.params["q"])
        return httpx.Response(200, json=osm_rows or [])
    monkeypatch.setattr(resolver, "_osm", providers.OSMProvider(httpx.MockTransport(osm)))
    monkeypatch.setattr(resolver, "_photon", providers.PhotonProvider(
        httpx.MockTransport(lambda r: httpx.Response(200, json={"features": []}))))
    return osm_seen


# ------------------------------------------------------------------------------------------------ Uber Maps adapter
def test_uber_token_and_autocomplete_follow_the_docs(monkeypatch):
    fake = FakeUber(autocomplete=[entity("u01:01:a", "Manyata Tech Park", "Nagavara, Bengaluru")],
                    details=details("u01:01:a", 13.046, 77.621))
    use(monkeypatch, fake)
    res = run(resolver.resolve(Target(raw="Manyata Tech Park", name="Manyata Tech Park", entity_type="building")))
    tok = fake.seen[0]
    assert tok.url.host == "auth.uber.com" and tok.url.path == "/oauth/v2/token"
    body = tok.content.decode()
    assert "grant_type=client_credentials" in body and "scope=maps-apis" in body       # form-encoded, not JSON
    ac = next(r for r in fake.seen if r.url.path.endswith("/autocomplete"))
    assert ac.url.host == "api.uber.com" and ac.url.path == "/maps/beta/autocomplete"
    assert ac.url.params["query"] == "Manyata Tech Park" and ac.url.params["country_code"] == "IN"
    assert ac.url.params["context"] == "destination" and ac.headers["authorization"] == "Bearer tok"
    det = next(r for r in fake.seen if r.url.path.endswith("/details"))
    assert det.url.params["id"] == "u01:01:a"
    assert res.confidence == "high" and res.places[0].lat == 13.046 and res.places[0].provider == "uber"
    assert res.places[0].provider_id == "u01:01:a"


def test_autocomplete_empty_falls_back_to_fulltextsearch(monkeypatch):
    fake = FakeUber(autocomplete=[], fulltext=[entity("u01:01:b", "Prestige Tech Park", "Kadubeesanahalli, Bengaluru")],
                    details=details("u01:01:b", 12.938, 77.695))
    use(monkeypatch, fake)
    res = run(resolver.resolve(Target(raw="Prestige Tech Park", name="Prestige Tech Park", entity_type="building")))
    assert any(r.url.path.endswith("/fulltextsearch") for r in fake.seen)
    assert res.places and res.places[0].name == "Prestige Tech Park"


def test_details_without_coordinates_are_dropped(monkeypatch):
    fake = FakeUber(autocomplete=[entity("u01:01:c", "Manyata Tech Park", "Bengaluru")],
                    details={"u01:01:c": {"entity": {"id": "u01:01:c", "location": {"address": "x"}}}})
    use(monkeypatch, fake)
    res = run(resolver.resolve(Target(raw="Manyata Tech Park", name="Manyata Tech Park")))
    assert not res.places and res.question


def test_invalid_credentials_fall_back_to_openstreetmap(monkeypatch):
    fake = FakeUber(token_status=401)
    osm_seen = use(monkeypatch, fake, osm_rows=[{"name": "Manyata Tech Park", "lat": "13.046", "lon": "77.621",
                                                 "category": "landuse", "type": "commercial", "place_id": 1,
                                                 "display_name": "Manyata Tech Park, Bengaluru",
                                                 "address": {"city": "Bengaluru"}}])
    res = run(resolver.resolve(Target(raw="Manyata Tech Park", name="Manyata Tech Park")))
    assert osm_seen and res.places[0].provider == "osm"
    assert SECRET not in str(res)


def test_timeout_falls_back_to_openstreetmap(monkeypatch):
    fake = FakeUber(timeout_paths=("/autocomplete",))
    osm_seen = use(monkeypatch, fake, osm_rows=[])
    res = run(resolver.resolve(Target(raw="Manyata Tech Park", name="Manyata Tech Park")))
    assert osm_seen and res.confidence in ("none", "low")


def test_provider_ids_are_never_mixed():
    osm_place = Place("X", lat=1, lng=1, provider="osm", provider_id="123")
    with pytest.raises(providers.ProviderError):
        run(providers.UberMapsProvider().details(osm_place))


def test_uber_maps_is_off_by_default(monkeypatch):
    monkeypatch.setattr(settings, "uber_maps_enabled", False)
    assert [p.name for p in resolver.providers()] == ["osm", "photon"]


def test_multiple_buildings_with_distance_from_uber(monkeypatch):
    fake = FakeUber(autocomplete=[entity("u:1", "Google", "Bagmane Tech Park, Bengaluru", dist=4200),
                                  entity("u:2", "Google", "RMZ Infinity, Bengaluru", dist=9800)],
                    details={**details("u:1", 12.98, 77.66), **details("u:2", 13.0, 77.69)})
    use(monkeypatch, fake)
    res = run(resolver.resolve(Target(raw="Google office", name="Google office", entity_type="office")))
    assert res.confidence == "medium" and len(res.places) == 2


# ------------------------------------------------------------------------------------------------ extractor
def test_rules_split_pickup_and_destination():
    ex = extractor.from_rules("Hey Aura, book me a cab from my current location to Prestige Tech Park.")
    assert ex.destination.name == "Prestige Tech Park" and ex.pickup.entity_type == "current_location"


@pytest.mark.parametrize("text,name,extra", [
    ("Take me to Manyata Tech Park.", "Manyata Tech Park", {}),
    ("Drop me at the Google office in Bangalore.", "Google office", {"city": "Bengaluru", "entity_type": "office"}),
    ("I want to go to the building near Marathahalli Bridge.", "building", {"near": "Marathahalli Bridge"}),
    ("Bhai mujhe Prestige Tech Park drop kar de.", "Prestige Tech Park", {}),
    ("Mujhe airport jaana hai.", "airport", {"entity_type": "airport"}),
    ("Take me to the nearest metro station.", "metro station", {"nearest": True, "entity_type": "metro"}),
])
def test_rules_understand_the_examples(text, name, extra):
    d = extractor.from_rules(text).destination
    assert d.name == name
    for k, v in extra.items():
        assert getattr(d, k) == v


def test_rules_saved_and_previous():
    assert extractor.from_rules("Take me to my office.").destination.saved == "office"
    assert extractor.from_rules("book a cab to my PG").destination.saved == "pg"
    assert extractor.from_rules("take me to the same place I visited yesterday").destination.previous == "yesterday"
    assert extractor.from_rules("mujhe kal wali jagah le chalo").destination.previous == "yesterday"


def test_llm_extraction_is_validated_and_cannot_invent_names(monkeypatch):
    from app.services import llm_service as L

    async def fake_chat(messages, **kw):
        return {"intent": "book_ride", "pickup_is_current_location": True, "pickup": None,
                "destination": {"raw_text": "the tech park near the lake", "name": "Embassy Tech Village",   # invented
                                "entity_type": "building", "near": "Bellandur lake", "city": "", "saved_place": ""},
                "ambiguous": False, "clarification": None}
    monkeypatch.setattr(L.llm_service, "chat_json", fake_chat)
    ex = run(extractor.from_llm("take me to the tech park near Bellandur lake"))
    assert ex.source == "llm" and ex.destination.name == "" and ex.destination.near == "Bellandur lake"


def test_llm_failure_falls_back_to_rules(monkeypatch):
    from app.services import llm_service as L

    async def broken(messages, **kw):
        raise L.LLMServiceError("down")
    monkeypatch.setattr(L.llm_service, "chat_json", broken)
    ex = run(extractor.extract("I want to go somewhere near the big building by the bridge please quickly now"))
    assert ex.source == "rules"


def test_llm_bad_json_shape_is_rejected(monkeypatch):
    from app.services import llm_service as L

    async def bad(messages, **kw):
        return {"intent": "book_ride", "destination": "not an object"}
    monkeypatch.setattr(L.llm_service, "chat_json", bad)
    assert run(extractor.from_llm("take me there")) is None


# ------------------------------------------------------------------------------------------------ normaliser / ranker
def test_hinglish_normalisation():
    assert "drop" in normalizer.hinglish("Prestige Tech Park drop kar de")
    assert normalizer.hinglish("mujhe airport jaana hai").startswith("me airport go")
    assert "near" in normalizer.hinglish("mall ke paas")
    assert "yesterday" not in normalizer.hinglish("kal office jaana hai")      # "kal" alone isn't yesterday


def test_city_aliases():
    assert normalizer.find_city("Google office in Bangalore") == ("Bengaluru", "Google office")
    assert normalizer.find_city("Prestige Tech Park")[0] == ""


def test_ranker_drops_wrong_city_and_bus_depots():
    t = Target(raw="", name="Manyata Tech Park", city="Mumbai")
    p = Place("Manyata Tech Park", "Bengaluru", 13.0, 77.6, city="Bengaluru")
    assert ranker.rank(t, [p]) == []
    t = Target(raw="", name="airport", entity_type="airport")
    depot = Place("Bengaluru Airport Bus Depot", "", 13.2, 77.69, kind="landuse/industrial")
    blr = Place("Kempegowda International Airport", "", 13.19, 77.70, kind="aeroway/aerodrome")
    assert [x.name for x in ranker.rank(t, [depot, blr], kind_search=True)] == ["Kempegowda International Airport"]


def test_ranker_distance_breaks_ties_when_location_known():
    t = Target(raw="", name="Google", entity_type="office")
    far = Place("Google", "", 13.2, 77.9, city="Bengaluru")
    near = Place("Google", "", 12.98, 77.66, city="Bengaluru")
    ranked = ranker.rank(t, [far, near], bias=(12.97, 77.65))
    assert ranked[0] is near and ranked[0].distance_km < 2


def test_exact_name_beats_longer_similar_names():
    t = Target(raw="", name="Prestige Tech Park", entity_type="building")
    cands = [Place("Prestige Tech Pacific Park", "", 12.938, 77.695, city="Bangalore East"),
             Place("Prestige Tech Park", "", 12.942, 77.694, city="Bangalore East"),
             Place("Prestige Featherlite Tech Park", "", 12.981, 77.721, city="Bangalore East")]
    ranked = ranker.rank(t, cands)
    assert ranked[0].name == "Prestige Tech Park" and ranker.confidence(ranked, t) == "high"
