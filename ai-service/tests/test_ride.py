"""Rides via Uber's deep link, with the location engine: natural-language destinations, Hinglish, ambiguity, saved
places, trip history, wrong-city protection, confirmation and the link. OpenStreetMap and the LLM are mocked."""
from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.core.config import settings
from app.travel import ride
from app.travel.location import extractor, places, providers, resolver

USER = "u-ride"


def row(name, lat, lon, city, cat="place", typ="locality", area="", display=None):
    return {"name": name, "lat": str(lat), "lon": str(lon), "category": cat, "type": typ, "place_id": f"{name}@{lat},{lon}",
            "display_name": display or f"{name}, {area + ', ' if area else ''}{city}, India",
            "address": {"city": city, **({"suburb": area} if area else {})}}


MANYATA = row("Manyata Tech Park", 13.046, 77.621, "Bengaluru", "landuse", "commercial", "Kempapura")
PRESTIGE = row("Prestige Tech Park", 12.938, 77.695, "Bengaluru", "landuse", "commercial", "Panathur")
OSM = {
    "manyata tech park": [MANYATA],
    "manyata tech park mumbai": [],
    "prestige tech park": [PRESTIGE],
    "google office bengaluru": [],
    "google bengaluru": [row("Google", 12.978, 77.727, "Bengaluru", "office", "company", "EPIP Zone"),
                         row("Google", 12.993, 77.761, "Bengaluru", "office", "company", "Kadugodi")],
    "marathahalli bridge": [],
    "marathahalli": [row("Marathahalli", 12.956, 77.701, "Bengaluru", "place", "suburb")],
    "airport bengaluru": [row("Kempegowda International Airport", 13.1986, 77.7066, "Bengaluru", "aeroway", "aerodrome",
                              "Devanahalli"),
                          row("HAL Airport", 12.95, 77.668, "Bengaluru", "aeroway", "aerodrome")],
    "bengaluru airport": [row("Bengaluru Airport Bus Depot", 13.202, 77.696, "Bengaluru", "landuse", "industrial")],
    "airport mumbai": [row("Chhatrapati Shivaji Maharaj International Airport", 19.0896, 72.8656, "Mumbai", "aeroway",
                           "aerodrome", "Vile Parle"),
                       row("Navi Mumbai International Airport", 18.99, 73.07, "Navi Mumbai", "aeroway", "aerodrome")],
    "koramangala": [row("Koramangala", 12.9352, 77.6245, "Bengaluru", "place", "suburb"),
                    row("Koramangala", 12.9353, 77.6246, "Bengaluru", "place", "suburb")],   # listed twice
    "indiranagar": [row("Indiranagar", 12.9784, 77.6408, "Bengaluru", "place", "suburb")],
    "mg road": [row("MG Road", 12.9756, 77.6066, "Bengaluru", "highway", "primary"),
                row("MG Road", 18.5196, 73.875, "Pune", "highway", "primary")],
    "bad coords": [{"name": "Nowhere", "lat": "999", "lon": "0", "display_name": "Nowhere"}],
}


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"].lower()
        calls.append(q)
        if q == "down":
            return httpx.Response(503)
        return httpx.Response(200, json=OSM.get(q, []))
    monkeypatch.setattr(resolver, "_osm", providers.OSMProvider(httpx.MockTransport(handler)))

    def photon(request: httpx.Request) -> httpx.Response:       # the fallback: refuses "down", knows nothing else
        return httpx.Response(503 if request.url.params["q"].lower() == "down" else 200, json={"features": []})
    monkeypatch.setattr(resolver, "_photon", providers.PhotonProvider(httpx.MockTransport(photon)))

    async def no_sleep(_):
        return None
    monkeypatch.setattr(providers.asyncio, "sleep", no_sleep)

    async def no_llm(text):
        return None
    monkeypatch.setattr(extractor, "from_llm", no_llm)
    monkeypatch.setattr(settings, "uber_client_id", "PUBLICID123")
    monkeypatch.setattr(settings, "uber_maps_enabled", False)
    monkeypatch.setattr(settings, "places_secret", "test-secret")
    monkeypatch.setattr(places, "DATA", tmp_path)
    ride._sessions.clear()
    ride._last_drop.clear()
    return calls


def run(c):
    return asyncio.run(c)


def say(text, user=USER):
    return run(ride.handle(text, user))


def drop_of(link: str) -> dict:
    return json.loads(parse_qs(urlparse(link).query)["drop[0]"][0])


# ------------------------------------------------------------------------------------------------ the link
def test_link_follows_uber_universal_link_format():
    drop = ride.Place("Kempegowda International Airport", "Devanahalli, Bengaluru", 13.1986, 77.7066)
    link = ride.uber_link(drop)
    u = urlparse(link)
    assert u.scheme == "https" and u.netloc == "m.uber.com" and u.path == "/looking"
    q = parse_qs(u.query)
    assert q["client_id"] == ["PUBLICID123"] and "pickup" not in q
    assert json.loads(q["drop[0]"][0])["addressLine1"] == "Kempegowda International Airport"
    assert "%5B0%5D" in link and " " not in link


def test_secret_is_never_in_the_link(monkeypatch):
    monkeypatch.setattr(settings, "uber_client_secret", "TOPSECRET")
    assert "TOPSECRET" not in ride.uber_link(ride.Place("X", "", 12.9, 77.6))


@pytest.mark.parametrize("lat,lng", [(None, 77.6), (999, 77.6), (12.9, 500), (0, 0), (float("nan"), 77.6)])
def test_invalid_coordinates_never_make_a_link(lat, lng):
    with pytest.raises(ValueError):
        ride.uber_link(ride.Place("X", "", lat, lng))


# ------------------------------------------------------------------------------------------------ the spec's examples
def test_exact_name():
    r = say("Take me to Manyata Tech Park.")
    assert r.link and drop_of(r.link)["addressLine1"] == "Manyata Tech Park" and "Shall I open Uber" in r.say


def test_company_name_offers_the_offices_never_picks_one():
    r = say("Drop me at the Google office in Bangalore.")
    assert r.link is None and "2 possible places" in r.say and "EPIP Zone" in r.say and "Kadugodi" in r.say
    r = say("the Kadugodi one")
    assert r.link and "Kadugodi" in drop_of(r.link)["addressLine2"]


def test_conversational_landmark_offers_the_landmark():
    r = say("I want to go to the building near Marathahalli Bridge.")
    assert r.link is None and "which building near Marathahalli Bridge" in r.say and "Marathahalli" in r.say
    r = say("yes")
    assert r.link and drop_of(r.link)["addressLine1"] == "Marathahalli"


def test_hinglish():
    r = say("Bhai mujhe Prestige Tech Park drop kar de.")
    assert r.link and drop_of(r.link)["addressLine1"] == "Prestige Tech Park"
    r = say("Mujhe Manyata Tech Park jaana hai.", "u2")
    assert r.link and drop_of(r.link)["addressLine1"] == "Manyata Tech Park"


def test_hindi_airport_asks_which_then_never_a_bus_depot():
    r = say("Mujhe airport jaana hai.")
    assert r.link is None and r.say.endswith("Which airport?")
    r = say("Bengaluru airport")
    assert r.link and drop_of(r.link)["addressLine1"] == "Kempegowda International Airport"


def test_ambiguous_mall_asks():
    r = say("Take me to the mall.")
    assert r.link is None and r.say.endswith("Which mall?")


def test_wrong_city_is_never_picked_but_is_named():
    r = say("Take me to Manyata Tech Park in Mumbai")
    assert r.link is None and "in Bengaluru, not in Mumbai" in r.say and r.say.endswith("?")
    r = say("yes")
    assert r.link and drop_of(r.link)["addressLine1"] == "Manyata Tech Park"


def test_city_with_two_airports_asks_which():
    r = say("cab to Mumbai airport")
    assert r.link is None and "Navi Mumbai International Airport" in r.say and "Chhatrapati" in r.say


def test_nearest_without_location_asks():
    r = say("Take me to the nearest metro station.")
    assert r.link is None and "can't see your location" in r.say


# ------------------------------------------------------------------------------------------------ saved places
def test_saved_office_flow():
    r = say("Take me to my office.")
    assert r.link is None and "don't have your office saved" in r.say
    ride._sessions.clear()
    r = say("my office is at Prestige Tech Park")
    assert r.say.startswith("Save Prestige Tech Park") and r.say.endswith("as your office?")
    r = say("yes")
    assert "Saved" in r.say
    r = say("Take me to my office.")
    assert r.link and drop_of(r.link)["addressLine1"] == "Prestige Tech Park"


def test_save_it_after_a_trip_and_forget():
    say("Take me to Manyata Tech Park.")
    ride.opened(USER)                                     # the user said yes and Uber opened
    r = say("save it as my office")
    assert r.say.startswith("Save Manyata Tech Park")
    assert "Saved" in say("yes").say
    assert places.saved(USER, "office").name == "Manyata Tech Park"
    assert "forgotten your office" in say("forget my office").say
    assert places.saved(USER, "office") is None


def test_saved_places_are_encrypted(tmp_path):
    places.save(USER, "home", ride.Place("Koramangala", "Koramangala, Bengaluru", 12.93, 77.62))
    raw = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    assert b"Koramangala" not in raw and USER.encode() not in raw


def test_same_place_as_yesterday():
    r = say("Take me to the same place I visited yesterday.")
    assert r.link is None and "don't have a ride you opened yesterday" in r.say
    ride._sessions.clear()
    places.record_trip(USER, ride.Place("Indiranagar", "Indiranagar, Bengaluru", 12.9784, 77.6408, city="Bengaluru"))
    data = places._read(USER)
    data["history"][-1]["at"] = int(time.time()) - 86400          # it was yesterday
    places._write(USER, data)
    r = say("take me to the same place as yesterday")
    assert r.link and drop_of(r.link)["addressLine1"] == "Indiranagar"


def test_saved_places_off_without_a_secret(monkeypatch):
    monkeypatch.setattr(settings, "places_secret", "")
    monkeypatch.setattr(settings, "swiggy_token_secret", "")
    assert "can't keep saved places" in say("Take me to my office.").say


# ------------------------------------------------------------------------------------------------ robustness
def test_empty_transcript():
    assert say("") is None and say("   ") is None


def test_no_results_asks_for_a_landmark():
    r = say("take me to Zzyzx Plaza")
    assert r.link is None and "couldn't identify" in r.say and "landmark" in r.say


def test_geocoder_down_is_said_plainly():
    r = say("book a cab to down")
    assert "can't look up places right now" in r.say and r.link is None


def test_invalid_coordinates_from_the_map_are_dropped():
    assert say("book a cab to bad coords").link is None


def test_duplicates_are_one_place():
    r = say("uber to Koramangala")
    assert r.link and "pickup your current location" in r.say


def test_several_places_list_and_choose():
    r = say("get me an uber to MG Road")
    assert r.link is None and "Pune" in r.say
    r = say("the second one")
    assert r.link and "Pune" in drop_of(r.link)["addressLine2"]


def test_from_and_to_both():
    r = say("book a cab from Koramangala to Indiranagar")
    assert r.link and "pickup Koramangala" in r.say and drop_of(r.link)["addressLine1"] == "Indiranagar"


def test_missing_destination_is_asked():
    r = say("book me a cab")
    assert r.say == "Where would you like to go?" and r.link is None
    r = say("to Indiranagar")
    assert r.link and drop_of(r.link)["addressLine1"] == "Indiranagar"


def test_decline_and_change():
    assert say("uber to Koramangala").link
    r = say("actually change it to Indiranagar")
    assert r.link and drop_of(r.link)["addressLine1"] == "Indiranagar"
    r = say("no")
    assert r.say == "Okay, I won't open Uber." and USER not in ride._sessions


def test_bounded_searches(env):
    say("take me to Zzyzx Plaza")
    assert len(env) <= resolver.MAX_QUERIES


def test_not_ours():
    for text in ["open uber", "cab from Delhi to Agra", "train from Pune to Mumbai", "how much is an uber to the airport",
                 "share a cab to the airport", "play kesariya", "what can you do", "take me to the website",
                 "take me to settings"]:
        assert say(text) is None, text


# ------------------------------------------------------------------------------------------------ conversation route
def test_converse_confirm_yes_opens_uber_records_trip_and_never_books():
    from app.routers import companion
    c = lambda m: run(companion._converse(companion.ConverseRequest(message=m, userId=USER)))
    r = c("book me a cab to Koramangala")
    assert "Shall I open Uber" in r.say and r.do == []
    r = c("yes")
    assert r.do and r.do[0].args["url"].startswith("https://m.uber.com/looking?")
    assert "isn't booked until you confirm it in Uber" in r.say
    assert places.previous(USER, "last")[0].name == "Koramangala"


def test_converse_says_when_it_waits_for_an_answer():
    from app.routers import companion
    c = lambda m: run(companion.converse(companion.ConverseRequest(message=m, userId=USER)))
    r = c("book me a cab to the airport")
    assert r.say.endswith("Which airport?") and r.expectAnswer
    r = c("Bengaluru airport")
    assert "Shall I open Uber" in r.say and r.expectAnswer
    r = c("no")
    assert r.say == "Okay, I won't open Uber." and not r.expectAnswer


def test_asks_detects_a_question_anywhere():
    from app.routers.companion import asks
    assert asks("Which airport? Tell me the city, like 'Mumbai airport'.")
    assert not asks("Opening Uber for this trip. Check the fare there.")
    assert not asks("The URL is https://x.com/?q=1 and that's it.")


def test_intercity_cab_keeps_ground_flow():
    from app.travel import ground
    assert isinstance(ground.handle("cab from Delhi to Agra"), ground.Reply)
    assert ride.is_ride_request("book me a cab to the airport")


def test_nominatim_refused_falls_back_to_photon(monkeypatch):
    """Seen on Render 2026-12-05: Nominatim refuses the server; Photon (same OpenStreetMap data) answers."""
    monkeypatch.setattr(resolver, "_osm", providers.OSMProvider(httpx.MockTransport(lambda r: httpx.Response(403))))

    def photon(request):
        return httpx.Response(200, json={"features": [
            {"geometry": {"coordinates": [77.694, 12.942]},
             "properties": {"name": "Prestige Tech Park", "osm_key": "landuse", "osm_value": "commercial",
                            "city": "Bangalore East", "countrycode": "IN", "osm_type": "W", "osm_id": 1}},
            {"geometry": {"coordinates": [-0.1, 51.5]},
             "properties": {"name": "Prestige Tech Park", "countrycode": "GB", "osm_key": "landuse",
                            "osm_value": "commercial", "city": "London"}}]})
    monkeypatch.setattr(resolver, "_photon", providers.PhotonProvider(httpx.MockTransport(photon)))
    r = say("Bhai mujhe Prestige Tech Park drop kar de")
    assert r.link and drop_of(r.link)["addressLine1"] == "Prestige Tech Park"
    assert drop_of(r.link)["latitude"] == 12.942                      # India only: the London one is dropped


def test_every_reply_that_waits_ends_with_its_question():
    """People answer as soon as they hear the question; AURA listens only after it stops talking."""
    for text in ["Take me to Manyata Tech Park.", "Book a cab to the airport.", "Take me to the mall.",
                 "Drop me at the Google office in Bangalore.", "I want to go to the building near Marathahalli Bridge.",
                 "Take me to Manyata Tech Park in Mumbai"]:
        ride._sessions.clear()
        r = say(text)
        assert r.say.rstrip().endswith("?"), (text, r.say)
