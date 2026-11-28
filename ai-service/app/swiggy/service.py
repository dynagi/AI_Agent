"""What AURA does with a connected Swiggy account: search food and Instamart, read and fill carts, read orders and
track them. Never orders or pays (mcp_client.BLOCKED_TOOLS).

Tool names and fields from /builders/docs/reference/food/*.md and /instamart/*.md (2026-11-28). The Food cart's
item shape (update_food_cart.cartItems) isn't documented, so filling a Food cart waits until it is read from a live
tools/list. Read live on 2026-11-28: cartItems[] = {menu_item_id, quantity, variants[] | variantsV2[]
{group_id, variation_id}, addons[] {choice_id, group_id}} (variants for items with "variations", variantsV2 for items
with "variantsV2", never both). Instamart's update_cart is documented ({spinId, skuId, quantity})."""
from __future__ import annotations

import time

from app.swiggy import auth
from app.swiggy.mcp_client import SwiggyError, mcp

_addr: dict[tuple[str, str], tuple[float, str | None]] = {}   # (user, server) -> (when, default address id)
ADDR_TTL_S = 600


async def _token(user_id: str) -> str:
    return await auth.token_for(user_id)


async def default_address(user_id: str, server: str) -> str | None:
    """The saved address Swiggy itself suggests (None when the user has none saved)."""
    hit = _addr.get((user_id, server))
    if hit and time.time() - hit[0] < ADDR_TTL_S:
        return hit[1]
    data = await mcp.call(server, await _token(user_id), "get_addresses", {})
    res = data.get("resolution") or {}
    aid = res.get("defaultAddressId") or next((a.get("id") for a in data.get("addresses") or [] if a.get("id")), None)
    _addr[(user_id, server)] = (time.time(), aid)
    return aid


async def _need_address(user_id: str, server: str) -> str:
    aid = await default_address(user_id, server)
    if not aid:
        raise SwiggyError("bad_input", "You have no saved address on Swiggy. Add one in the Swiggy app first.")
    return aid


# ------------------------------------------------------------------------------------------------ food
def food_search_results(data: dict) -> list[dict]:
    """search_menu's items in AURA's shape (keeps ids, sizes and add-ons so a chosen dish can go in the cart)."""
    items = []
    for it in data.get("items") or []:
        items.append({"name": it.get("name"), "price": it.get("price"), "isVeg": it.get("isVeg"),
                      "inStock": None if it.get("inStock") is None else bool(it.get("inStock")),
                      "menuItemId": it.get("menu_item_id"), "restaurantId": it.get("restaurant_id"),
                      "restaurantName": it.get("restaurant_name"), "rating": it.get("rating"),
                      "isBestseller": it.get("isBestseller"), "hasVariants": it.get("hasVariants"),
                      "hasAddons": it.get("hasAddons"), "imageUrl": it.get("imageUrl"),
                      "variations": it.get("variations") or [], "variantsV2": it.get("variantsV2") or [],
                      "addons": it.get("addons") or []})
    return items


async def food_search(user_id: str, query: str, restaurant_id: str | None = None) -> dict:
    """Dishes matching `query`. With restaurant_id (a dish already chosen there), Swiggy keeps to that restaurant."""
    aid = await _need_address(user_id, "food")
    args = {"query": query, "addressId": aid}
    if restaurant_id:
        args["restaurantIdOfAddedItem"] = str(restaurant_id)
    data = await mcp.call("food", await _token(user_id), "search_menu", args)
    return {"query": query, "addressId": aid, "items": food_search_results(data), "hasMore": data.get("hasMore")}


async def restaurant_search(user_id: str, query: str) -> dict:
    aid = await _need_address(user_id, "food")
    data = await mcp.call("food", await _token(user_id), "search_restaurants", {"query": query, "addressId": aid})
    return {"query": query, "restaurants": data.get("restaurants") or [], "dishes": data.get("dishes") or []}


async def food_cart(user_id: str) -> dict:
    aid = await _need_address(user_id, "food")
    return await mcp.call("food", await _token(user_id), "get_food_cart", {"addressId": aid})


async def food_set_cart(user_id: str, restaurant_id: str, items: list[dict], restaurant_name: str | None = None) -> dict:
    """Sets the Swiggy food cart (one restaurant) to these items, then returns Swiggy's priced cart. Cart only."""
    cart_items = []
    for it in items:
        mid = it.get("menu_item_id") or it.get("menuItemId")
        qty = 1 if it.get("quantity") is None else int(it["quantity"])
        if not mid or qty < 1:
            raise SwiggyError("bad_input", "Each item needs menu_item_id and a quantity of at least 1.")
        entry: dict = {"menu_item_id": str(mid), "quantity": qty}
        if it.get("variants") and it.get("variantsV2"):
            raise SwiggyError("bad_input", "Use variants or variantsV2, not both (whichever the menu item has).")
        if it.get("variants"):
            entry["variants"] = [{"group_id": v.get("group_id", v.get("groupId")),
                                  "variation_id": v.get("variation_id", v.get("variationId"))} for v in it["variants"]]
        if it.get("variantsV2"):
            entry["variantsV2"] = [{"group_id": v["group_id"], "variation_id": v["variation_id"]} for v in it["variantsV2"]]
        if it.get("addons"):
            entry["addons"] = [{"choice_id": a["choice_id"], "group_id": a["group_id"]} for a in it["addons"]]
        cart_items.append(entry)
    if not cart_items:
        raise SwiggyError("bad_input", "Nothing to put in the cart.")
    token = await _token(user_id)
    aid = await _need_address(user_id, "food")
    args = {"restaurantId": str(restaurant_id), "cartItems": cart_items, "addressId": aid}
    if restaurant_name:
        args["restaurantName"] = restaurant_name
    await mcp.call("food", token, "update_food_cart", args)
    return await mcp.call("food", token, "get_food_cart", {"addressId": aid})   # the priced cart, as Swiggy shows it


async def food_clear_cart(user_id: str) -> dict:
    return await mcp.call("food", await _token(user_id), "flush_food_cart", {})


async def food_orders(user_id: str, active_only: bool = False) -> list[dict]:
    aid = await _need_address(user_id, "food")
    data = await mcp.call("food", await _token(user_id), "get_food_orders",
                          {"addressId": aid, "activeOnly": active_only, "orderCount": 5})
    return data.get("orders") or []


async def food_track(user_id: str) -> list[dict]:
    data = await mcp.call("food", await _token(user_id), "track_food_order", {})
    return data.get("orders") or []


# ------------------------------------------------------------------------------------------------ instamart
async def instamart_search(user_id: str, query: str) -> dict:
    aid = await _need_address(user_id, "instamart")
    data = await mcp.call("instamart", await _token(user_id), "search_products", {"query": query, "addressId": aid})
    products = []
    for p in data.get("products") or []:
        for v in p.get("variations") or []:
            price = v.get("price") or {}
            sla = v.get("sla") or {}
            products.append({"name": v.get("displayName") or p.get("displayName"),
                             "brand": v.get("brandName") or p.get("brand"),
                             "quantity": v.get("quantityDescription"), "price": price.get("offerPrice"),
                             "mrp": price.get("mrp"), "inStock": v.get("isInStockAndAvailable"),
                             "spinId": v.get("spinId"), "skuId": v.get("skuId"),
                             "promoted": p.get("isPromoted"), "maxQuantity": v.get("maxQuantity"),
                             "eta": f"{sla.get('value')} {sla.get('unit')}".strip() if sla.get("value") else None,
                             "imageUrl": v.get("imageUrl")})
    return {"query": query, "addressId": aid, "products": products}


async def instamart_cart(user_id: str) -> dict:
    return await mcp.call("instamart", await _token(user_id), "get_cart", {})


async def instamart_set_cart(user_id: str, items: list[dict], *, replace: bool = False) -> dict:
    """Puts items in the Instamart cart. update_cart replaces the whole cart, so unless `replace`, what is already
    there is kept and quantities for the same item are set to the new value. Cart only: never checks out."""
    clean = []
    for it in items:
        spin, sku = it.get("spinId"), it.get("skuId")
        qty = 1 if it.get("quantity") is None else int(it["quantity"])     # 0 removes the item
        if not spin or not sku or qty < 0:
            raise SwiggyError("bad_input", "Each item needs spinId, skuId and a quantity.")
        clean.append({"spinId": str(spin), "skuId": str(sku), "quantity": qty})
    token = await _token(user_id)
    aid = await _need_address(user_id, "instamart")
    merged: dict[str, dict] = {}
    if not replace:
        current = await mcp.call("instamart", token, "get_cart", {})
        for it in current.get("items") or []:
            if it.get("spinId") and it.get("skuId"):
                merged[str(it["spinId"])] = {"spinId": str(it["spinId"]), "skuId": str(it["skuId"]),
                                             "quantity": int(it.get("quantity") or 1)}
    for it in clean:
        merged[it["spinId"]] = it
    final = [it for it in merged.values() if it["quantity"] > 0]
    data = await mcp.call("instamart", token, "update_cart", {"selectedAddressId": aid, "items": final})
    return data


async def instamart_clear_cart(user_id: str) -> dict:
    return await mcp.call("instamart", await _token(user_id), "clear_cart", {})


async def instamart_orders(user_id: str, active_only: bool = False) -> list[dict]:
    data = await mcp.call("instamart", await _token(user_id), "get_orders",
                          {"count": 5, "activeOnly": active_only, "orderType": "INSTAMART"})
    return data.get("orders") or []


# ------------------------------------------------------------------------------------------------ verification
async def tool_schemas(user_id: str, server: str) -> list[dict]:
    """Swiggy's live tool list with input schemas (to confirm field shapes, e.g. the Food cart's items)."""
    tools = await mcp.list_tools(server, await _token(user_id))
    return [{"name": t.get("name"), "inputSchema": t.get("inputSchema")} for t in tools]
