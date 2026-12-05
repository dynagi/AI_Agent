"""Shared shapes for the location engine."""
from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class Place:
    name: str                    # spoken name ("Kempegowda International Airport")
    address: str = ""            # display address
    lat: float | None = None
    lng: float | None = None
    current: bool = False        # the phone's current location (Uber fills it in)
    area: str = ""               # locality, for telling places apart ("Ashok Nagar")
    city: str = ""               # always said, so "MG Road" is never ambiguous ("Bengaluru")
    kind: str = ""               # OpenStreetMap category/type ("aeroway/aerodrome") or Uber categories
    provider: str = ""           # "osm" | "uber" | "saved"; ids are never mixed across providers
    provider_id: str = ""        # the provider's own id (Uber Details needs it)
    score: float = 0.0           # ranking score (higher is better)
    distance_km: float | None = None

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
        out = ", ".join([self.name] + list(dict.fromkeys(bits)))
        if self.distance_km is not None:
            out += f" ({self.distance_km:.0f} km away)" if self.distance_km >= 1 else " (under 1 km away)"
        return out


@dataclass
class Target:
    """What the user said about one end of the trip, understood."""
    raw: str                          # their own words for it ("the Google office near Marathahalli")
    name: str = ""                    # the place itself, filler removed ("Google office")
    entity_type: str = ""             # building | office | business | mall | hospital | college | metro | airport |
                                      # railway_station | landmark | area | saved | current_location | previous | ""
    near: str = ""                    # a landmark it is near ("Marathahalli Bridge")
    city: str = ""                    # a city the user named ("Bengaluru")
    saved: str = ""                   # a saved-place nickname ("office", "pg", "home")
    previous: str = ""                # "yesterday" | "last" (the same place as before)
    nearest: bool = False             # "the nearest metro station"


@dataclass
class Extracted:
    is_ride: bool
    pickup: Target | None = None      # None: current location
    destination: Target | None = None
    clarification: str | None = None  # a question to ask instead of searching
    source: str = "rules"             # rules | llm


@dataclass
class Resolution:
    confidence: str                   # high | medium | low | none
    places: list[Place] = field(default_factory=list)   # best first; one for high, up to three for medium
    question: str | None = None       # what to ask when confidence is low / none
    queries: list[str] = field(default_factory=list)    # searches that were made (for logs and tests)
