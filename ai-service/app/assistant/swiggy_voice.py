"""Spoken Swiggy requests answered from the user's own Swiggy account (official Swiggy MCP):

  "find paneer pizza on Swiggy"            -> dishes with restaurant and price
  "search amul milk on Instamart"           -> products with pack size and price
  "what's in my Instamart cart"             -> the cart and total, as Swiggy reports them
  "where is my Swiggy order" / "my Swiggy orders" -> live tracking / recent orders

Orders ("order X from Swiggy", "add milk to my Instamart cart") keep their existing flow. Nothing here orders or pays.
Off (returns None, older routes answer) until the server has a Swiggy setup; asks the user to connect when they haven't."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import structlog

from app.swiggy import auth, service
from app.swiggy.mcp_client import SwiggyError

logger = structlog.get_logger()

SWIGGY = re.compile(r"\bswiggy\b|\binsta\s?mart\b", re.I)
INSTAMART = re.compile(r"\binsta\s?mart\b", re.I)
ORDER_VERB = re.compile(r"\b(order|buy|purchase|add|deliver|mangwa\w*|mangao|bhej\w*|kharid\w*|get me|bring)\b", re.I)
SEARCH = re.compile(r"\b(find|search|look for|look up|show|check|price|prices|cost|how much|available|menu|"
                    r"dhoond\w*|dhund\w*|dikhao|khojo|kitne ka|kitna)\b", re.I)
CART_Q = re.compile(r"\b(what'?s|what is|show|check|read)\b.*\bcart\b|\bcart\b.*\b(what|kya|dikhao|show)\b", re.I)
TRACK = re.compile(r"\b(where is|where'?s|track|status of|kab aayega|kahan hai|kitna time)\b.*\border\b|"
                   r"\border\b.*\b(status|kab aayega|kahan hai|where)\b", re.I)
HISTORY = re.compile(r"\b(my|last|recent|past|previous|pichl\w*)\b.*\borders?\b|\border history\b", re.I)
_DROP = re.compile(r"\b(?:hey aura|aura|please|can you|could you|find|search for|search|look for|look up|show me|show|"
                   r"check|price of|prices of|price|how much (?:is|are|does|do)|how much|cost|costs|is|are|available|"
                   r"menu|for|me|the|some|a|an|on|in|at|from|via|swiggy|instamart|insta mart|food|pe|par|se|mein|"
                   r"dhoond\w*|dhund\w*|dikhao|khojo|kitne ka|kitna|karo|kar do|do|what|whats)\b", re.I)

CONNECT = ("Your Swiggy account isn't connected to AURA yet. In AURA, open Integrations and tap Connect next to "
           "Swiggy; you sign in on Swiggy's own page. Then ask me again.")


@dataclass
class SwiggyReply:
    say: str
    data: dict = field(default_factory=dict)


def _rs(x) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return ""
    return f"₹{v:,.0f}" if abs(v - round(v)) < 0.01 else f"₹{v:,.2f}"


def _what(text: str) -> str:
    q = _DROP.sub(" ", text)
    q = re.sub(r"[^\w\s]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def kind_of(text: str) -> str | None:
    t = text or ""
    if not SWIGGY.search(t):
        return None
    if TRACK.search(t):
        return "track"
    if HISTORY.search(t) and not ORDER_VERB.search(re.sub(r"\borders?\b", "", t)):
        return "history"
    if CART_Q.search(t) and not re.search(r"\badd\b", t, re.I):
        return "cart"
    if ORDER_VERB.search(t):
        return None                     # ordering keeps its own flow
    if SEARCH.search(t):
        return "search"
    return None


def _failed(exc: SwiggyError) -> str:
    if exc.kind == "auth":
        return ("Your Swiggy sign-in has expired. In AURA, open Integrations and tap Connect next to Swiggy, then ask "
                "me again.")
    if exc.kind == "bad_input" and exc.message:
        return exc.message
    if exc.kind == "busy":
        return "Swiggy is busy right now. Please try again in a minute."
    return "I couldn't reach Swiggy right now, so I won't guess. Please try again in a bit."


async def answer(text: str, user_id: str | None) -> SwiggyReply | None:
    kind = kind_of(text)
    if kind is None or not auth.configured():
        return None
    if not user_id or user_id == "anonymous" or not auth.connected(user_id):
        return SwiggyReply(CONNECT, {"swiggy": {"connected": False}})
    instamart = bool(INSTAMART.search(text))
    try:
        if kind == "search":
            return await _search(text, user_id, instamart)
        if kind == "cart":
            return await _cart(user_id, instamart)
        if kind == "track":
            return await _track(user_id, instamart)
        return await _history(user_id, instamart)
    except SwiggyError as exc:
        logger.info("swiggy_voice_failed", kind=kind, error=exc.kind)
        return SwiggyReply(_failed(exc), {"swiggy": {"error": exc.kind}})


async def _search(text: str, user_id: str, instamart: bool) -> SwiggyReply:
    q = _what(text)
    if not q:
        return SwiggyReply("What should I look for on " + ("Instamart" if instamart else "Swiggy") + "?")
    if instamart:
        res = await service.instamart_search(user_id, q)
        items = [p for p in res["products"] if p.get("price") is not None]
        items.sort(key=lambda p: (p.get("inStock") is False, bool(p.get("promoted"))))
        if not items:
            return SwiggyReply(f"Instamart didn't show any {q} for your address.", {"swiggy": res})
        def size(p):   # "Amul Taaza Milk 1 Ltr" already says its size
            q = p.get("quantity") or ""
            return "" if not q or re.sub(r"\W", "", q.lower()) in re.sub(r"\W", "", p["name"].lower()) else ", " + q
        rows = "; ".join(f"{p['name']}{size(p)}, {_rs(p['price'])}"
                         + (", out of stock" if p.get("inStock") is False else "") for p in items[:3])
        eta = next((p["eta"].lower() for p in items if p.get("eta")), None)
        return SwiggyReply(f"From Swiggy Instamart: {rows}." + (f" Delivery in about {eta}." if eta else "")
                           + " I haven't added anything to your cart.", {"swiggy": res})
    res = await service.food_search(user_id, q)
    items = [i for i in res["items"] if i.get("price") is not None and i.get("inStock") is not False]
    if not items:
        return SwiggyReply(f"Swiggy didn't show any {q} that can be delivered to your address right now.",
                           {"swiggy": res})
    rows = "; ".join(f"{i['name']} from {i.get('restaurantName') or 'a restaurant'}, {_rs(i['price'])}"
                     for i in items[:3])
    return SwiggyReply(f"From Swiggy: {rows}. Say \"order\" with the dish and restaurant if you want one; I'll "
                       "ask before anything goes in your cart.", {"swiggy": res})


async def _cart(user_id: str, instamart: bool) -> SwiggyReply:
    if instamart:
        c = await service.instamart_cart(user_id)
        items = c.get("items") or []
        if not items or c.get("cartAbsent"):
            return SwiggyReply("Your Instamart cart is empty.", {"swiggy": c})
        rows = "; ".join(f"{i.get('quantity', 1)} × {i.get('itemName')}" for i in items[:6])
        total = (c.get("billBreakdown") or {}).get("toPay", {}).get("value") or c.get("cartTotalAmount")
        return SwiggyReply(f"Your Instamart cart: {rows}." + (f" To pay: {total}." if total else "")
                           + " You pay in the Swiggy app.", {"swiggy": c})
    c = await service.food_cart(user_id)
    d = c.get("data") or c
    items = d.get("items") or []
    if not items:
        return SwiggyReply("Your Swiggy food cart is empty.", {"swiggy": c})
    rows = "; ".join(f"{i.get('quantity', 1)} × {i.get('name')}" for i in items[:6])
    rest = (d.get("restaurant") or {}).get("name")
    to_pay = (d.get("pricing") or {}).get("to_pay")
    return SwiggyReply(f"Your Swiggy cart{' from ' + rest if rest else ''}: {rows}."
                       + (f" To pay: {_rs(to_pay)}." if to_pay is not None else "") + " You pay in the Swiggy app.",
                       {"swiggy": c})


async def _track(user_id: str, instamart: bool) -> SwiggyReply:
    if instamart:
        orders = await service.instamart_orders(user_id, active_only=True)
        if not orders:
            return SwiggyReply("You have no Instamart order on the way.", {"swiggy": orders})
        o = orders[0]
        msg = o.get("statusMessage") or o.get("currentStatus") or o.get("status")
        return SwiggyReply(f"Your Instamart order{' from ' + o['storeName'] if o.get('storeName') else ''}: {msg}.",
                           {"swiggy": orders})
    orders = await service.food_track(user_id)
    if not orders:
        return SwiggyReply("You have no Swiggy food order on the way.", {"swiggy": orders})
    o = orders[0]
    parts = [o.get("title"), o.get("subtitle"), o.get("etaText")]
    return SwiggyReply("Your Swiggy order: " + ". ".join(p for p in parts if p) + ".", {"swiggy": orders})


async def _history(user_id: str, instamart: bool) -> SwiggyReply:
    if instamart:
        orders = await service.instamart_orders(user_id)
        if not orders:
            return SwiggyReply("I don't see any Instamart orders in the last 15 days.", {"swiggy": orders})
        rows = "; ".join(f"{o.get('itemCount')} items for {_rs(o.get('totalAmount'))}"
                         + (f" from {o['storeName']}" if o.get("storeName") else "") for o in orders[:3])
        return SwiggyReply(f"Your recent Instamart orders: {rows}.", {"swiggy": orders})
    orders = await service.food_orders(user_id)
    if not orders:
        return SwiggyReply("I don't see any recent Swiggy food orders.", {"swiggy": orders})
    rows = "; ".join(f"{o.get('orderedItems')} from {o.get('restaurantName')}, {o.get('orderTotal')}"
                     for o in orders[:3])
    return SwiggyReply(f"Your recent Swiggy orders: {rows}.", {"swiggy": orders})
