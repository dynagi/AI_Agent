"""Local rides via Uber's deep link: parsing, asking, ambiguity, confirmation, the link itself, and the conversation
route. The geocoder is mocked (no network)."""
from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest

from app.core.config import settings
from app.travel import ride

USER = "u-ride"

PLACES = {
    "kempegowda international airport": [{"name": "Kempegowda International Airport", "lat": "13.1986", "lon": "77.7066",
                                          "display_name": "Kempegowda International Airport, Devanahalli, Bengaluru, Karnataka"}],
    # live 2026-12-05: "Bengaluru airport" gives only the bus depot; "airport Bengaluru" gives the airport
    "bengaluru airport": [{"name": "Bengaluru Airport Bus Depot", "lat": "13.2020", "lon": "77.6960", "category": "landuse",
                           "type": "industrial", "display_name": "Bengaluru Airport Bus Depot, Doddasanne, Karnataka"}],
    "airport bengaluru": [{"name": "Kempegowda International Airport", "lat": "13.1986", "lon": "77.7066",
                           "category": "aeroway", "type": "aerodrome",
                           "display_name": "Kempegowda International Airport, Devanahalli, Bengaluru, Karnataka"},
                          {"name": "HAL Airport", "lat": "12.9499", "lon": "77.6682", "category": "aeroway", "type": "aerodrome",
                           "display_name": "HAL Airport, Bengaluru, Karnataka"}],
    "airport mumbai": [{"name": "Chhatrapati Shivaji Maharaj International Airport", "lat": "19.0896", "lon": "72.8656",
                        "category": "aeroway", "type": "aerodrome", "display_name": "CSMIA, Mumbai, Maharashtra"},
                       {"name": "Navi Mumbai International Airport", "lat": "18.9900", "lon": "73.0700",
                        "category": "aeroway", "type": "aerodrome", "display_name": "NMIA, Navi Mumbai, Maharashtra"}],
    "delhi airport": [{"name": "Delhi Airport Bus Depot", "lat": "28.55", "lon": "77.10", "category": "landuse",
                       "type": "industrial", "display_name": "Delhi Airport Bus Depot, Delhi"}],
    "mg road": [{"name": "MG Road", "lat": "12.9756", "lon": "77.6066", "display_name": "MG Road, Bengaluru, Karnataka"},
                {"name": "MG Road", "lat": "18.5196", "lon": "73.8750", "display_name": "MG Road, Pune, Maharashtra"},
                {"name": "MG Road", "lat": "12.9757", "lon": "77.6067", "display_name": "MG Road, Bengaluru, Karnataka"}],
    "koramangala": [{"name": "Koramangala", "lat": "12.9352", "lon": "77.6245", "display_name": "Koramangala, Bengaluru, Karnataka"}],
    "indiranagar": [{"name": "Indiranagar", "lat": "12.9784", "lon": "77.6408", "display_name": "Indiranagar, Bengaluru, Karnataka"}],
    "bad coords": [{"name": "Nowhere", "lat": "999", "lon": "0", "display_name": "Nowhere"}],
}


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params["q"].lower()
        calls.append(request)
        if q == "down":
            return httpx.Response(503)
        return httpx.Response(200, json=PLACES.get(q, []))
    transport = httpx.MockTransport(handler)
    real = ride.geocode

    async def geocode(query, *, transport_=None, **kw):
        return await real(query, transport=transport)
    monkeypatch.setattr(ride, "geocode", geocode)

    async def no_sleep(_):
        return None
    monkeypatch.setattr(ride.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(settings, "uber_client_id", "PUBLICID123")
    ride._sessions.clear()
    ride._geo_cache.clear()
    return calls


def run(c):
    return asyncio.run(c)


def say(text):
    return run(ride.handle(text, USER))


def drop_of(link: str) -> dict:
    q = parse_qs(urlparse(link).query)
    return json.loads(q["drop[0]"][0])


# ------------------------------------------------------------------------------------------------ the link
def test_link_follows_uber_universal_link_format():
    drop = ride.Place("Kempegowda International Airport", "Devanahalli, Bengaluru", 13.1986, 77.7066)
    link = ride.uber_link(drop)
    u = urlparse(link)
    assert u.scheme == "https" and u.netloc == "m.uber.com" and u.path == "/looking"
    q = parse_qs(u.query)
    assert q["client_id"] == ["PUBLICID123"] and "pickup" not in q          # no pickup: Uber uses current location
    d = json.loads(q["drop[0]"][0])
    assert d == {"latitude": 13.1986, "longitude": 77.7066, "addressLine1": "Kempegowda International Airport",
                 "addressLine2": "Devanahalli, Bengaluru"}
    assert "%5B0%5D" in link and " " not in link                          # brackets and JSON are URL-encoded
    with_pick = ride.uber_link(drop, ride.Place("Koramangala", "", 12.9352, 77.6245))
    assert json.loads(parse_qs(urlparse(with_pick).query)["pickup"][0])["addressLine1"] == "Koramangala"


def test_secret_is_never_in_the_link(monkeypatch):
    monkeypatch.setattr(settings, "uber_client_secret", "TOPSECRET")
    link = ride.uber_link(ride.Place("X", "", 12.9, 77.6))
    assert "TOPSECRET" not in link


@pytest.mark.parametrize("lat,lng", [(None, 77.6), (999, 77.6), (12.9, 500), (0, 0), (float("nan"), 77.6)])
def test_invalid_coordinates_never_make_a_link(lat, lng):
    with pytest.raises(ValueError):
        ride.uber_link(ride.Place("X", "", lat, lng))


def test_geocoder_drops_invalid_coordinates():
    assert say("book a cab to bad coords").say.startswith("I couldn't find")


# ------------------------------------------------------------------------------------------------ the 12 scenarios
def test_1_cab_to_the_airport_asks_which_then_confirms():
    r = say("Book me a cab to the airport")
    assert r.link is None and r.say.startswith("Which airport?")
    r = say("Bengaluru airport")
    assert r.link and "Kempegowda International Airport" in r.say and "Shall I open Uber" in r.say
    assert "pickup your current location" in r.say and "nothing is booked until you confirm in Uber" in r.say


def test_2_from_my_pg_to_office_asks_for_addresses_never_guesses():
    r = say("Get me a cab from my PG to office")
    assert r.link is None and "don't have your office saved" in r.say
    r = say("Indiranagar")
    assert r.link is None and "don't have your pg saved" in r.say
    r = say("Koramangala")
    assert r.link and "pickup Koramangala" in r.say and "destination Indiranagar" in r.say
    assert json.loads(parse_qs(urlparse(r.link).query)["pickup"][0])["addressLine1"] == "Koramangala"


def test_3_destination_only_uses_current_location():
    r = say("uber to Koramangala")
    assert r.link and "pickup your current location" in r.say and "pickup" not in parse_qs(urlparse(r.link).query)


def test_4_pickup_and_destination_both_given():
    r = say("book a cab from Koramangala to Indiranagar")
    assert r.link and "pickup Koramangala" in r.say and drop_of(r.link)["addressLine1"] == "Indiranagar"


def test_5_missing_destination_is_asked():
    r = say("book me a cab")
    assert r.say == "Where would you like to go?" and r.link is None
    r = say("to Indiranagar")
    assert r.link and drop_of(r.link)["addressLine1"] == "Indiranagar"


def test_6_ambiguous_place_lists_choices():
    r = say("get me an uber to MG Road")
    assert r.link is None and "more than one MG Road" in r.say and "Pune" in r.say
    assert r.say.count(";") == 1                    # the two Bengaluru rows are one place
    r = say("the second one")
    assert r.link and "Pune" in drop_of(r.link)["addressLine2"]


def test_7_location_permission_not_needed_current_location_is_ubers():
    r = say("cab from here to Indiranagar")
    assert r.link and "your current location" in r.say and "pickup" not in parse_qs(urlparse(r.link).query)


def test_8_geocoder_unreachable_is_said_plainly():
    r = say("book a cab to down")
    assert "can't look up places right now" in r.say and r.link is None


def test_10_decline():
    assert say("uber to Koramangala").link
    r = say("no")
    assert r.say == "Okay, I won't open Uber." and USER not in ride._sessions


def test_11_change_destination_before_confirming():
    assert say("uber to Koramangala").link
    r = say("actually change it to Indiranagar")
    assert r.link and drop_of(r.link)["addressLine1"] == "Indiranagar" and "Shall I open Uber" in r.say


def test_not_ours():
    for text in ["open uber", "cab from Delhi to Agra", "train from Pune to Mumbai", "how much is an uber to the airport",
                 "share a cab to the airport", "play kesariya", "what can you do"]:
        assert say(text) is None, text


# ------------------------------------------------------------------------------------------------ conversation route
def test_converse_confirm_yes_opens_uber_and_says_not_booked():
    from app.routers import companion
    c = lambda m: run(companion._converse(companion.ConverseRequest(message=m, userId=USER)))
    r = c("book me a cab to Koramangala")
    assert "Shall I open Uber" in r.say and r.do == []                    # nothing opened before "yes"
    r = c("yes")
    assert r.do and r.do[0].type == "open_url" and r.do[0].args["url"].startswith("https://m.uber.com/looking?")
    assert "isn't booked until you confirm it in Uber" in r.say and "booked" not in r.say.replace("isn't booked", "")


def test_converse_no_opens_nothing_and_a_later_yes_does_not_open_it():
    from app.routers import companion
    c = lambda m: run(companion._converse(companion.ConverseRequest(message=m, userId=USER)))
    c("book me a cab to Koramangala")
    r = c("no")
    assert r.say == "Okay, I won't open Uber." and r.do == []
    from app.assistant import links
    assert links.latest(USER) == []


def test_intercity_cab_keeps_ground_flow():
    from app.travel import ground
    assert isinstance(ground.handle("cab from Delhi to Agra"), ground.Reply)
    assert ground.handle("book me a cab to the airport") is None and ride.is_ride_request("book me a cab to the airport")


def test_airport_is_never_a_bus_depot():
    r = say("uber to Bengaluru airport")
    assert r.link and drop_of(r.link)["addressLine1"] == "Kempegowda International Airport"   # not HAL, not the depot


def test_city_with_two_airports_asks_which():
    r = say("cab to Mumbai airport")
    assert r.link is None and "Navi Mumbai International Airport" in r.say and "Chhatrapati" in r.say


def test_only_a_depot_found_offers_nothing():
    r = say("cab to Delhi airport")
    assert r.link is None and r.say.startswith("I couldn't find")


def test_converse_says_when_it_waits_for_an_answer():
    from app.routers import companion
    c = lambda m: run(companion.converse(companion.ConverseRequest(message=m, userId=USER)))
    r = c("book me a cab to the airport")
    assert r.say.startswith("Which airport?") and r.expectAnswer           # question isn't the last sentence
    r = c("Bengaluru airport")
    assert "Shall I open Uber" in r.say and r.expectAnswer
    r = c("no")
    assert r.say == "Okay, I won't open Uber." and not r.expectAnswer


def test_asks_detects_a_question_anywhere():
    from app.routers.companion import asks
    assert asks("Which airport? Tell me the city, like 'Mumbai airport'.")
    assert asks("What would you like to try?")
    assert not asks("Opening Uber for this trip. Check the fare there.")
    assert not asks("The URL is https://x.com/?q=1 and that's it.")
