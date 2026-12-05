"""Turning spoken English / Hindi / Hinglish ride requests into clean place text, without losing place words."""
from __future__ import annotations

import re

# Hinglish / Hindi travel words -> English (only words that never form part of a place name)
_HI = [
    (r"\bmujhe\b|\bmuje\b|\bmereko\b|\bhume\b|\bhumein\b", " me "),
    (r"\b(?:jaana|jana|jaana hai|jana hai|jaanaa)\b", " go "),
    (r"\b(?:chhod|chod|chhodo|chodo|drop kar(?:o| do| de| dena)?|chhod do|chhod de|chod de|chod do)\b", " drop "),
    (r"\b(?:le chalo|le chal|le jao|le jaao|pahuncha do|pahuncha de)\b", " take me "),
    (r"\b(?:ke paas|ke pass|ke samne|ke saamne|ke najdeek|ke nazdeek|ke bagal mein)\b", " near "),
    (r"\b(?:sabse paas wala|sabse paas wali|sabse najdeek|nazdeeki|paas wala|paas wali)\b", " nearest "),
    # "kal" is both yesterday and tomorrow, so it only counts next to "same place" ("kal wali jagah")
    (r"\bkal (?:wali|wala) jagah\b|\b(?:wahi|wohi|usi) jagah (?:jahan|jaha) kal\b", " the same place as yesterday "),
    (r"\b(?:wahi jagah|wohi jagah|usi jagah)\b", " the same place "),
    (r"\b(?:ghar)\b", " home "),
    (r"\b(?:daftar)\b", " office "),
    (r"\b(?:cab|gaadi|gadi|taxi)\s+(?:book\s+)?(?:karo|kar do|kar de|karna hai|chahiye)\b", " book a cab "),
]
# filler at the start or end of a spoken command
_FILLER = re.compile(
    r"^(?:(?:hey|hi|ok|okay)\s+)?(?:aura[,\s]+)?(?:bhai|bro|yaar|please|pls|can you|could you|will you|kindly|just)?[,\s]*",
    re.I)
_TAIL = re.compile(r"\s*\b(?:please|pls|bhai|yaar|bro|right now|now|asap|jaldi|abhi|na|hai|hain|do|de|dena)\s*[.!?]*$", re.I)

CITY_ALIASES = {
    "bangalore": "Bengaluru", "bengaluru": "Bengaluru", "bombay": "Mumbai", "mumbai": "Mumbai", "gurgaon": "Gurugram",
    "gurugram": "Gurugram", "calcutta": "Kolkata", "kolkata": "Kolkata", "madras": "Chennai", "chennai": "Chennai",
    "delhi": "Delhi", "new delhi": "New Delhi", "noida": "Noida", "pune": "Pune", "poona": "Pune", "hyderabad": "Hyderabad",
    "ahmedabad": "Ahmedabad", "jaipur": "Jaipur", "kochi": "Kochi", "cochin": "Kochi", "goa": "Goa", "lucknow": "Lucknow",
    "chandigarh": "Chandigarh", "indore": "Indore", "bhopal": "Bhopal", "nagpur": "Nagpur", "mysore": "Mysuru",
    "mysuru": "Mysuru", "coimbatore": "Coimbatore", "thane": "Thane", "navi mumbai": "Navi Mumbai",
    "visakhapatnam": "Visakhapatnam", "vizag": "Visakhapatnam", "surat": "Surat", "patna": "Patna", "kanpur": "Kanpur",
}
_CITY_RX = re.compile(r"\b(?:in|at|,)?\s*(" + "|".join(sorted((re.escape(c) for c in CITY_ALIASES), key=len, reverse=True))
                      + r")\b(?:\s+city)?", re.I)


def hinglish(text: str) -> str:
    t = f" {text} "
    for rx, en in _HI:
        t = re.sub(rx, en, t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


def clean(text: str) -> str:
    t = _FILLER.sub("", (text or "").strip())
    prev = None
    while prev != t:
        prev, t = t, _TAIL.sub("", t)
    return re.sub(r"\s+", " ", t).strip(" ,.?!")


def find_city(text: str) -> tuple[str, str]:
    """(canonical city, text with the city phrase removed). ("", text) when no known city is named."""
    m = None
    for m in _CITY_RX.finditer(text or ""):
        pass                                            # the last city named is the destination's
    if not m:
        return "", text
    city = CITY_ALIASES[m.group(1).lower()]
    rest = (text[:m.start()] + " " + text[m.end():]).strip(" ,")
    return city, re.sub(r"\s+", " ", rest)
