"""Filling a Swiggy cart from a spoken order through the official Swiggy API, instead of tapping the app.

Used by the shopping agent once the order is decided (the user has confirmed where needed). It picks the product the
user means, puts it in their real Swiggy cart, and reads back what Swiggy shows: items, prices and the amount to pay.
It never orders or pays: the user opens Swiggy to pay.

Picking a product (never guessed; when nothing fits, it says so):
  Instamart: every word of the request in the product name; the size asked for ("1 litre milk"); otherwise a single
             pack over multi-packs (seen: "amul taaza milk" -> a 12-pack first); in stock; not a promoted listing first.
  Food:      the dish words in the name; the restaurant asked for (hint) when given; in stock; no add-on the user must
             choose; size options set to the restaurant's default. All dishes go to one restaurant (Swiggy carts are
             per restaurant)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import structlog

from app.shopping import product_search as ps
from app.swiggy import service
from app.swiggy.mcp_client import SwiggyError  # noqa: F401  (raised to the caller)

logger = structlog.get_logger()

# more than one pack: "12 x 1 ltr", "1 ltr x 12" (Swiggy's own wording), "pack of 6", "combo"
_MULTI = re.compile(r"\d\s*[x×]\s*\d|[x×]\s*\d+\s*$|\bpack of\b|\bcombo\b", re.I)


@dataclass
class CartFill:
    say: str
    added: list[dict] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    to_pay: str | None = None
    cart: dict | None = None


def _rs(x) -> str:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return str(x or "")
    return f"₹{v:,.0f}" if abs(v - round(v)) < 0.01 else f"₹{v:,.2f}"


def _sentence(text: str) -> str:
    text = text.strip()
    return (text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")) if text else text


def _words_match(query: str, name: str) -> bool:
    return ps.matches_query(ps.strip_sizes(query) or query, name or "")


# ------------------------------------------------------------------------------------------------ instamart
def _qty(p: dict):
    return ps.parse_qty(p.get("quantity") or "") or ps.parse_qty(p.get("name") or "")


def _is_multi(p: dict) -> bool:
    return bool(_MULTI.search(p.get("quantity") or "") or _MULTI.search(p.get("name") or ""))


def _matching(query: str, products: list[dict], in_stock: bool = True) -> list[dict]:
    return [p for p in products if bool(p.get("inStock")) == in_stock and p.get("price") is not None
            and p.get("spinId") and p.get("skuId") and _words_match(query, p.get("name") or "")]


def pick_product(query: str, products: list[dict]) -> dict | None:
    """The pack the user means, or None. A size that was asked for is never swapped for another size."""
    want = ps.parse_qty(query)
    cands = _matching(query, products)
    asked_multi = bool(_MULTI.search(query or ""))
    if want:
        cands = [p for p in cands if (q := _qty(p)) and want.same_as(q)]
    if not cands:
        return None
    # the most relevant single (not multi-pack, not promoted) listing decides the size; then the cheapest of that size
    order = {id(p): i for i, p in enumerate(cands)}
    first = min(cands, key=lambda p: (0 if asked_multi else int(_is_multi(p)), bool(p.get("promoted")), order[id(p)]))
    size = _qty(first)
    if size is None:
        return first

    def same_kind(p: dict) -> bool:
        q = _qty(p)
        return (q is not None and size.same_as(q) and bool(p.get("promoted")) == bool(first.get("promoted"))
                and (asked_multi or _is_multi(p) == _is_multi(first)))
    return min([p for p in cands if same_kind(p)], key=lambda p: (float(p["price"]), order[id(p)]))


def why_missing(query: str, products: list[dict]) -> str:
    """Said when nothing fits: the asked size is out of stock / not sold, and the closest pack that is."""
    want = ps.parse_qty(query)
    name = ps.strip_sizes(query) or query
    if want:
        oos = [p for p in _matching(query, products, in_stock=False) if (q := _qty(p)) and want.same_as(q)]
        alt = pick_product(name, products)
        head = (f"{name} {want.label()} is out of stock" if oos else f"there's no {want.label()} pack of {name}")
        if alt:
            alt_q = alt.get("quantity") or (_qty(alt).label() if _qty(alt) else "")
            return f"{head}; {alt['name']}, {alt_q} is {_rs(alt['price'])} if you want that instead"
        return head
    if _matching(query, products, in_stock=False):
        return f"{name} is out of stock"
    return f"Instamart doesn't show {name}"


async def fill_instamart(user_id: str, items: list[dict]) -> CartFill:
    chosen, missing, reasons = [], [], []
    for it in items:
        name = it["name"]
        res = await service.instamart_search(user_id, ps.strip_sizes(name) or name)
        p = pick_product(name, res["products"])
        if p is None:
            missing.append(name)
            reasons.append(why_missing(name, res["products"]))
            continue
        qty = max(1, int(it.get("qty") or 1))
        if p.get("maxQuantity"):
            qty = min(qty, int(p["maxQuantity"]))
        chosen.append((p, qty))
    if not chosen:
        return CartFill(_sentence("; ".join(reasons)) + " So I haven't added anything.", missing=missing)
    await service.instamart_set_cart(user_id, [{"spinId": p["spinId"], "skuId": p["skuId"], "quantity": q}
                                               for p, q in chosen])
    cart = await service.instamart_cart(user_id)
    to_pay = ((cart.get("billBreakdown") or {}).get("toPay") or {}).get("value") or cart.get("cartTotalAmount")
    added = [{"name": p["name"], "quantity": p.get("quantity"), "price": p["price"], "qty": q} for p, q in chosen]
    rows = "; ".join(f"{q} × {p['name']}" + (f", {p['quantity']}" if p.get("quantity") and
                     re.sub(r"\W", "", p["quantity"].lower()) not in re.sub(r"\W", "", p["name"].lower()) else "")
                     + f" ({_rs(p['price'])})" for p, q in chosen)
    say = f"Added to your Swiggy Instamart cart: {rows}."
    if reasons:
        say += " Not added: " + "; ".join(reasons) + "."
    say += (f" To pay: {to_pay}." if to_pay else "") + " Open Swiggy to check out; I don't place the order."
    return CartFill(say, added, missing, str(to_pay) if to_pay else None, cart)


# ------------------------------------------------------------------------------------------------ food
def _needs_choice(item: dict) -> bool:
    """An add-on group the user must choose from (min > 0): AURA can't choose it for them."""
    return any((g.get("minAddons") or 0) > 0 for g in item.get("addons") or [])


def _default_variants(item: dict) -> dict:
    if item.get("variantsV2"):
        sel = []
        for g in item["variantsV2"]:
            vs = [v for v in g.get("variations") or [] if v.get("inStock") is not False]
            v = next((v for v in vs if v.get("default")), vs[0] if vs else None)
            if v is None:
                return {"_unavailable": True}
            sel.append({"group_id": g.get("groupId"), "variation_id": v.get("id")})
        return {"variantsV2": sel}
    if item.get("variations"):
        vs = [v for v in item["variations"] if v.get("inStock") is not False]
        v = next((v for v in vs if v.get("default")), vs[0] if vs else None)
        if v is None:
            return {"_unavailable": True}
        return {"variants": [{"group_id": v.get("groupId"), "variation_id": v.get("id")}]}
    return {}


def pick_dish(query: str, items: list[dict], hint: str | None = None, restaurant_id: str | None = None) -> dict | None:
    hint_words = [w for w in ps.tokens(hint or "") if len(w) >= 3]
    cands = []
    for i, it in enumerate(items):
        if it.get("inStock") is False or it.get("price") is None or not it.get("menuItemId") or not it.get("restaurantId"):
            continue
        if restaurant_id and str(it["restaurantId"]) != str(restaurant_id):
            continue
        if not _words_match(query, it.get("name") or "") or _needs_choice(it):
            continue
        if "_unavailable" in _default_variants(it):
            continue
        rest = ps.tokens(it.get("restaurantName") or "")
        hint_miss = 0 if not hint_words else (0 if all(w in rest for w in hint_words) else 1)
        cands.append(((hint_miss, i), it))
    if not cands:
        return None
    best = min(cands, key=lambda c: c[0])
    if hint_words and best[0][0] == 1:
        return None                     # the restaurant asked for doesn't have it: don't swap restaurants silently
    return best[1]


async def fill_food(user_id: str, items: list[dict]) -> CartFill:
    rid = rname = None
    cart_items, chosen, missing = [], [], []
    for it in items:
        name, hint = it["name"], it.get("hint")
        found = (await service.food_search(user_id, name, rid))["items"]
        dish = pick_dish(name, found, hint, rid)
        if dish is None:
            missing.append(name + (f" from {hint}" if hint else "") + (f" at {rname}" if rname and not hint else ""))
            continue
        rid, rname = rid or str(dish["restaurantId"]), rname or dish.get("restaurantName")
        qty = max(1, int(it.get("qty") or 1))
        cart_items.append({"menu_item_id": dish["menuItemId"], "quantity": qty, **_default_variants(dish)})
        chosen.append((dish, qty))
    if not cart_items:
        return CartFill(f"Swiggy didn't show {', '.join(missing)} that can be delivered to you right now, so nothing "
                        "was added.", missing=missing)
    cart = await service.food_set_cart(user_id, rid, cart_items, rname)
    d = cart.get("data") or cart
    to_pay = (d.get("pricing") or {}).get("to_pay")
    rows = "; ".join(f"{q} × {dish['name']} ({_rs(dish['price'])})" for dish, q in chosen)
    say = f"Added to your Swiggy cart from {rname}: {rows}."
    if missing:
        say += f" I couldn't find {', '.join(missing)}."
    say += (f" To pay with delivery and taxes: {_rs(to_pay)}." if to_pay is not None else "") \
        + " Open Swiggy to check out; I don't place the order."
    return CartFill(say, [{"name": d_["name"], "price": d_["price"], "qty": q, "restaurant": rname} for d_, q in chosen],
                    missing, _rs(to_pay) if to_pay is not None else None, cart)


async def fill(user_id: str, store: str, items: list[dict]) -> CartFill:
    """store: "Swiggy" (food) or "Swiggy Instamart". Raises SwiggyError when Swiggy can't be used."""
    if store == "Swiggy Instamart":
        out = await fill_instamart(user_id, items)
    else:
        out = await fill_food(user_id, items)
    logger.info("swiggy_cart_filled", store=store, added=len(out.added), missing=len(out.missing))
    return out
