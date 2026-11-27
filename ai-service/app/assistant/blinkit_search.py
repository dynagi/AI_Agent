"""Spoken Blinkit product search: "find 1 litre milk on Blinkit under ₹70", "compare Amul and Mother Dairy milk on
Blinkit", "find eggs and bread on Blinkit under ₹150 combined", "Blinkit pe sabse sasta chawal dikhao".

Answers from app/shopping/product_search.py only. Search never orders: anything that asks to order/buy/add to the
cart is left to the existing order flow (which asks before adding to a cart), and this reply carries no action.
Messages that don't name Blinkit keep their old routes (Google Shopping prices, web search)."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field

from app.assistant import links as L
from app.shopping import product_search as ps

BLINKIT = re.compile(r"\bblink\s?it\b", re.I)
ORDER = re.compile(r"\b(order|buy|purchase|add|cart|deliver|checkout|pay|mangwa\w*|mangao|bhej\w*|kharid\w*|"
                   r"get me|bring)\b", re.I)
CUE = re.compile(r"\b(find|search|look for|look up|show|check|compare|cheapest|lowest|cheap|price|prices|cost|costs|"
                 r"how much|available|availability|in stock|options?|under|below|less than|within|vs|versus|"
                 r"dhoond\w*|dhund\w*|dikhao|dikha|khojo|sasta|sasti|kitne ka|kitna|kitni)\b", re.I)
CROSS = re.compile(r"\b(verify|double[- ]?check|cross[- ]?check|confirm|are you sure|make sure)\b", re.I)
CHEAPEST = re.compile(r"\b(cheapest|lowest(?: price)?|cheap|sabse sasta|sabse sasti|sasta|sasti|best price|best value)\b", re.I)
COMBINED = re.compile(r"\b(combined|in total|total|together|altogether|milake|mila ke)\b", re.I)
COMPARE = re.compile(r"\b(compare|vs\.?|versus)\b", re.I)
_MONEY = r"(?:₹|rs\.?|inr)?\s*(\d+(?:\.\d+)?)\s*(?:rupees?|rupaye|rupay|rs\.?|₹)?"
BUDGET = [
    re.compile(rf"\b(?:under|below|less than|within|up ?to|max(?:imum)?|not more than|budget(?: of)?|for less than)\s*{_MONEY}", re.I),
    re.compile(rf"{_MONEY}\s*(?:se kam|ke andar|tak|or less|or under|max)\b", re.I),
]
# search-only Hinglish words (the shared normaliser covers ordering and tracking, not these)
_HI_WORDS = {"doodh": "milk", "dudh": "milk", "dahi": "curd", "chawal": "rice", "chaawal": "rice", "aata": "atta",
             "ande": "eggs", "anda": "eggs", "cheeni": "sugar", "chini": "sugar", "namak": "salt", "pyaaz": "onion",
             "pyaz": "onion", "aloo": "potato", "tamatar": "tomato", "makhan": "butter", "makkhan": "butter",
             "double roti": "bread", "aur": "and", "chai patti": "tea"}
_DROP_WORDS = [
    "hey aura", "aura", "please", "can you", "could you", "will you", "for me", "me", "the", "some", "a", "an", "of",
    "on", "from", "at", "in", "via", "using", "pe", "par", "mein", "se", "ko", "ka", "ki", "ke", "karo", "kar do",
    "kardo", "kar", "do", "find", "search for", "search", "look for", "look up", "show me", "show", "check if",
    "check its price", "its price", "and check", "check", "compare", "cheapest", "lowest price", "lowest", "cheap",
    "best price", "best value", "best", "price of", "prices of", "price", "prices", r"how much (?:is|are|does|do)",
    "how much", "cost", "costs", "what is", "what's", "is it", "are they", "available", "availability", "in stock",
    "options", "option", r"dhoond\w*", r"dhund\w*", "dikhao", "dikha", "khojo", "sabse", "sasta", "sasti", "kitne",
    "kitna", "kitni", "verify", r"double[- ]?check", r"cross[- ]?check", "confirm", "make sure", "combined",
    "in total", "total", "together", "altogether", "milake", "mila ke", "for", "get", "currently", "right now", "now",
    "today", "online", "is", "are", "there", "any", "i", "want", "to", "know", "tell", "what", "whats",
]
# longest phrases first, so "in stock" is removed whole rather than leaving "stock" behind
_DROP = re.compile(r"\b(?:" + "|".join(sorted(_DROP_WORDS, key=len, reverse=True)) + r")\b", re.I)
_SPLIT = re.compile(r"\s*(?:,|&|\band\b|\bvs\.?\b|\bversus\b|\bplus\b)\s*", re.I)
_VAGUE = {"", "this", "it", "this product", "that", "that product", "product", "item", "this item", "one"}


@dataclass
class FindReply:
    say: str
    data: dict = field(default_factory=dict)


def _hinglish(text: str) -> str:
    t = text
    for hi, en in _HI_WORDS.items():
        t = re.sub(rf"\b{hi}\b", en, t, flags=re.I)
    return t


def applies(text: str) -> bool:
    """A Blinkit search/compare/price request (not an order)."""
    t = _hinglish(text or "")
    return bool(BLINKIT.search(t) and CUE.search(t) and not ORDER.search(t))


def _budget(t: str) -> tuple[float | None, str]:
    for rx in BUDGET:
        m = rx.search(t)
        if m:
            return float(m.group(1)), (t[:m.start()] + " " + t[m.end():])
    return None, t


def _clean(part: str) -> str:
    p = _DROP.sub(" ", part)
    p = re.sub(r"[^\w\s.×]", " ", p)
    return re.sub(r"\s+", " ", p).strip(" .")


@dataclass
class Plan:
    asks: list[ps.Ask]
    mode: str                 # single | compare | basket
    budget: float | None
    labels: list[str]         # how to say each item


def plan(text: str) -> Plan | None:
    t = _hinglish(text or "").lower()
    cross = bool(CROSS.search(t))
    cheapest = bool(CHEAPEST.search(t))
    combined = bool(COMBINED.search(t))
    compare = bool(COMPARE.search(t))
    budget, t = _budget(t)
    t = BLINKIT.sub(" ", t)
    parts = [p for p in (_clean(x) for x in _SPLIT.split(t)) if p]
    if not parts or all(p in _VAGUE for p in parts):
        return None
    parts = parts[:3]
    if compare and len(parts) >= 2:
        # "compare amul and mother dairy milk": the product word said once at the end belongs to every brand
        words = ps.strip_sizes(parts[-1]).split()
        noun = words[-1] if len(words) > 1 else ""
        fixed = [p if (not noun or re.search(rf"\b{re.escape(noun)}\b", p)) else f"{p} {noun}" for p in parts]
        asks = [ps.Ask(query=ps.strip_sizes(p) or p, qty=ps.parse_qty(p), cheapest=True, cross_verify=cross)
                for p in fixed]
        return Plan(asks, "compare", budget, [ps.strip_sizes(p) or p for p in fixed])
    if len(parts) >= 2:
        asks = [ps.Ask(query=ps.strip_sizes(p) or p, qty=ps.parse_qty(p), cheapest=True, cross_verify=cross)
                for p in parts]
        return Plan(asks, "basket", budget, [p for p in parts])
    p = parts[0]
    q = ps.strip_sizes(p) or p
    if q in _VAGUE:
        return None
    return Plan([ps.Ask(query=q, qty=ps.parse_qty(p), budget=budget, cheapest=cheapest, cross_verify=cross)],
                "single", budget, [p])


# ------------------------------------------------------------------------------------------------ speaking results
def _rs(x: float) -> str:
    return f"₹{x:,.0f}" if abs(x - round(x)) < 0.01 else f"₹{x:,.2f}"


def _describe(li: ps.Listing, *, unit: bool = False) -> str:
    out = li.name
    qt = li.quantity_text
    if qt and qt.lower().replace(" ", "") not in li.name.lower().replace(" ", ""):
        out += f", {qt}"
    if li.price is not None:
        out += f", {_rs(li.price)}"
        if unit and li.unit_price is not None and li.unit_label:
            out += f" ({_rs(li.unit_price)} per {li.unit_label})"
    elif li.price_conflict:
        out += ", price unclear (" + " vs ".join(_rs(v) for v in sorted(set(li.all_prices))) + ")"
    else:
        out += ", no price shown"
    if li.availability == "out_of_stock":
        out += ", out of stock"
    elif li.availability == "conflicting":
        out += ", stock unclear"
    return out


def _confidence(li: ps.Listing) -> str:
    if li.confidence == "high":
        return "Two data sources agree on this price."
    if li.confidence == "moderate":
        cached = any(p.cached for p in li.offers)
        return "That's from one data source" + (", and may be up to a day old." if cached else ".")
    reasons = [r for r in li.reasons if not r.startswith("no delivery location")]
    if not reasons:
        return ""
    return "I'm not sure of it: " + "; ".join(reasons[:2]) + "."


def _location_note(out: ps.Outcome) -> str:
    if out.location.is_set:
        return ""
    return ("These prices are for the data provider's default area (New Delhi), not necessarily yours, until your "
            "delivery location is set. ")


def _failed(outcomes: list[ps.Outcome]) -> bool:
    return not any(o.any_data for o in outcomes)


FAILED = "I couldn't get live product data from Blinkit right now, so I won't guess a price. Please try again in a bit."
TAIL = "Prices and stock can change at checkout. I haven't added anything to a cart."


def _say_single(out: ps.Outcome, label: str) -> str:
    ask = out.ask
    if not out.listings:
        return f"Blinkit search didn't show any {label}. Try the brand name or a simpler product name."
    matching = out.matching
    unit = ask.cheapest or ask.qty is not None or ask.budget is not None
    want = f"{label}" + (f" under {_rs(ask.budget)}" if ask.budget is not None else "")
    if not matching:
        cheapest = out.listings[0]
        return (f"Nothing for {want} on Blinkit. The cheapest I saw is {_describe(cheapest, unit=True)}. "
                + _location_note(out) + TAIL)
    best = matching[0]
    parts = [f"On Blinkit I found {len(matching)} option{'s' if len(matching) != 1 else ''} for {want}.",
             f"Best match: {_describe(best, unit=unit)}."]
    n = ps.packs_needed(best, ask.qty)
    if ask.qty and best.qty and not ask.qty.same_as(best.qty):
        parts.insert(1, f"No {ask.qty.label()} pack showed up.")
        if n and n > 1 and best.price is not None:
            parts.append(f"You'd need {n} of these, {_rs(n * best.price)} in all.")
    elif ask.qty:
        cheaper = [li for li in matching[1:] if (c := ps.cost_for_need(li, ask.qty)) is not None
                   and best.price is not None and c < best.price - ps.PRICE_TOLERANCE]
        if cheaper:
            alt = cheaper[0]
            k = ps.packs_needed(alt, ask.qty)
            parts.append(f"Cheaper for {ask.qty.label()}: {k} × {alt.name} for {_rs(ps.cost_for_need(alt, ask.qty))}.")
    others = [li for li in matching[1:3]]
    if others:
        parts.append("Also: " + "; ".join(_describe(li, unit=unit) for li in others) + ".")
    conf = _confidence(best)
    if conf:
        parts.append(conf)
    if out.unpriced and ask.budget is not None:
        parts.append(f"{out.unpriced} result{'s' if out.unpriced != 1 else ''} had no price, so I left them out.")
    return " ".join(parts) + " " + _location_note(out) + TAIL


def _pick(out: ps.Outcome) -> ps.Listing | None:
    priced = [li for li in out.listings if li.price is not None and li.availability != "out_of_stock"]
    return priced[0] if priced else None


def _say_compare(outs: list[ps.Outcome], labels: list[str]) -> str:
    rows, picks = [], []
    for out, label in zip(outs, labels):
        li = _pick(out)
        if li is None:
            rows.append(f"{label}: nothing priced on Blinkit")
            continue
        label = li.brand or label.title()          # "Mother Dairy", not "mother dairy milk"
        picks.append((label, li))
        rows.append(f"{label}: {_describe(li, unit=True)}")
    text = "On Blinkit, " + "; ".join(rows) + "."
    same = [(lab, li) for lab, li in picks if li.unit_price is not None]
    if len(same) >= 2 and len({li.qty.base for _, li in same}) == 1:
        lab, li = min(same, key=lambda x: x[1].unit_price)
        tie = [x for x in same if abs(x[1].unit_price - li.unit_price) < 0.01]
        text += (" They cost the same per " + li.unit_label + "." if len(tie) > 1
                 else f" {lab} is cheaper per {li.unit_label}.")
    lows = [li for _, li in picks if li.confidence == "low" and _confidence(li)]
    if lows:
        text += " " + _confidence(lows[0])
    return text + " " + _location_note(outs[0]) + TAIL


def _say_basket(outs: list[ps.Outcome], labels: list[str], budget: float | None) -> str:
    picks, missing = [], []
    for out, label in zip(outs, labels):
        li = _pick(out)
        (picks.append((label, li, out.ask)) if li else missing.append(label))
    if missing:
        found = "; ".join(f"{lab}: {_describe(li)}" for lab, li, _ in picks)
        return (f"I couldn't find a priced {' or '.join(missing)} on Blinkit, so I can't give a total."
                + (f" Found: {found}." if found else "") + " " + TAIL)
    costs = [(lab, li, ps.cost_for_need(li, a.qty) if a.qty else li.price) for lab, li, a in picks]
    total = round(sum(c for _, _, c in costs), 2)
    rows = "; ".join(f"{_describe(li)}" for _, li, _ in costs)
    text = f"Cheapest on Blinkit: {rows}. That's {_rs(total)} in all"
    if budget is not None:
        text += (f", within your {_rs(budget)}." if total <= budget + 1e-9 else
                 f", {_rs(total - budget)} over your {_rs(budget)}; these were the cheapest I found, so nothing I "
                 "found fits that budget.")
    else:
        text += "."
    lows = [li for _, li, _ in costs if li.confidence == "low" and _confidence(li)]
    if lows:
        text += " " + _confidence(lows[0])
    return text + " " + _location_note(outs[0]) + TAIL


async def answer(text: str, user_id: str, *, search: ps.ProductSearch | None = None,
                 force: bool = False) -> FindReply | None:
    """The reply to a Blinkit product search, or None when the message isn't one or no provider can be used (then
    AURA's older routes answer as before). `force`: the caller already knows it's a Blinkit search."""
    engine = search or ps.get_search()
    if not engine.enabled or not (force or applies(text)):
        return None
    p = plan(text)
    if p is None:
        return FindReply("Which product should I look for on Blinkit? Say its name, like \"find Amul Taaza milk on "
                         "Blinkit\".")
    outs = list(await asyncio.gather(*(engine.search(a) for a in p.asks)))
    data = {"productSearch": [o.to_dict() for o in outs], "mode": p.mode}
    if _failed(outs):
        return FindReply(FAILED, data)
    if p.mode == "compare":
        say = _say_compare(outs, p.labels)
    elif p.mode == "basket":
        say = _say_basket(outs, p.labels, p.budget)
    else:
        say = _say_single(outs[0], p.labels[0])
    top = [li for o in outs for li in (o.matching[:3] if p.mode == "single" else o.listings[:1]) if li.product_url]
    L.remember(user_id, [L.Link(site="Blinkit", url=li.product_url, label=li.name) for li in top])
    return FindReply(re.sub(r"\s+", " ", say).strip(), data)
