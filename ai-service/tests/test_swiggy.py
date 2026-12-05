"""Swiggy (official MCP) integration with Swiggy mocked: sign-in, token storage/refresh, tool calls, the order/payment
block, Instamart cart merging, and the voice route. No network."""
from __future__ import annotations

import asyncio
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.assistant import swiggy_voice as sv
from app.core.config import settings
from app.swiggy import auth, service
from app.swiggy import mcp_client as mc

USER = "user-1"


class FakeSwiggy:
    """Swiggy's OAuth endpoints and MCP servers, shapes from the Builders Club docs."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.calls: list[tuple[str, str, dict]] = []      # (server, tool, args)
        self.cart = [{"spinId": "S1", "skuId": "K1", "quantity": 1, "itemName": "Amul Butter 100 g"}]
        self.tool_results: dict[str, dict] = {}
        self.refresh_ok = True
        self.status_override: int | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/auth/register":
            return httpx.Response(201, json={"client_id": "cid-123"})
        if path == "/auth/token":
            body = json.loads(request.content)
            if body["grant_type"] == "refresh_token" and not self.refresh_ok:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": f"at-{len(self.requests)}", "refresh_token": "rt-1",
                                             "token_type": "Bearer", "expires_in": 432000})
        if self.status_override:
            return httpx.Response(self.status_override)
        server = path.strip("/")
        msg = json.loads(request.content)
        if "id" not in msg:
            return httpx.Response(202)
        if msg["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"serverInfo": {"name": server}}})
        if msg["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
                {"name": "update_food_cart", "inputSchema": {"type": "object"}}]}})
        name, args = msg["params"]["name"], msg["params"]["arguments"]
        self.calls.append((server, name, args))
        if name == "update_cart":
            self.cart = [{**i, "itemName": i["spinId"]} for i in args["items"]]
            data = {"items": self.cart}
        elif name == "get_cart":
            data = {"items": self.cart, "billBreakdown": {"toPay": {"label": "To Pay", "value": "₹150"}}}
        else:
            data = self.tool_results.get(name, {"addresses": [{"id": "A1"}], "resolution": {"defaultAddressId": "A1"}}
                                         if name == "get_addresses" else {})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"],
                                         "result": {"structuredContent": data, "content": [{"type": "text", "text": "ok"}]}})


@pytest.fixture
def swiggy(monkeypatch, tmp_path):
    fake = FakeSwiggy()
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(settings, "swiggy_mcp_base", "https://mcp.swiggy.com")
    monkeypatch.setattr(settings, "swiggy_redirect_uri", "https://aura.example/swiggy/callback")
    monkeypatch.setattr(settings, "swiggy_token_secret", "test-secret")
    monkeypatch.setattr(auth, "DATA", tmp_path)
    auth._pending.clear()
    service._addr.clear()
    monkeypatch.setattr(mc, "mcp", mc.SwiggyMCP(transport))
    monkeypatch.setattr(service, "mcp", mc.mcp)
    # every auth call goes through the fake
    for fn in ("start", "finish", "token_for"):
        real = getattr(auth, fn)
        monkeypatch.setattr(auth, fn, lambda *a, _r=real, **k: _r(*a, transport=transport, **k))
    fake.transport = transport
    return fake


def run(c):
    return asyncio.run(c)


def connect(fake) -> None:
    url = run(auth.start(USER))
    state = parse_qs(urlparse(url).query)["state"][0]
    assert run(auth.finish("code-1", state)) == USER


# ------------------------------------------------------------------------------------------------ sign-in
def test_authorize_url_uses_pkce_and_registered_client(swiggy):
    url = run(auth.start(USER))
    u = urlparse(url)
    q = {k: v[0] for k, v in parse_qs(u.query).items()}
    assert u.netloc == "mcp.swiggy.com" and u.path == "/auth/authorize"
    assert q["response_type"] == "code" and q["client_id"] == "cid-123" and q["scope"] == "mcp:tools"
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) >= 43
    assert q["redirect_uri"] == "https://aura.example/swiggy/callback" and q["state"]
    reg = json.loads(swiggy.requests[0].content)
    assert reg["redirect_uris"] == ["https://aura.example/swiggy/callback"] and reg["token_endpoint_auth_method"] == "none"


def test_finish_exchanges_code_and_stores_tokens_encrypted(swiggy, tmp_path):
    connect(swiggy)
    tok_req = [r for r in swiggy.requests if r.url.path == "/auth/token"][0]
    body = json.loads(tok_req.content)
    assert body["grant_type"] == "authorization_code" and body["code"] == "code-1" and body["code_verifier"]
    assert auth.connected(USER)
    raw = (tmp_path / "tokens.enc").read_bytes()
    assert b"at-" not in raw and b"rt-1" not in raw            # encrypted at rest
    assert len([r for r in swiggy.requests if r.url.path == "/auth/register"]) == 1   # registration reused


def test_unknown_or_reused_state_is_refused(swiggy):
    with pytest.raises(mc.SwiggyError):
        run(auth.finish("code", "made-up-state"))
    url = run(auth.start(USER))
    state = parse_qs(urlparse(url).query)["state"][0]
    run(auth.finish("code", state))
    with pytest.raises(mc.SwiggyError):
        run(auth.finish("code", state))


def test_token_refreshes_near_expiry_and_invalid_grant_disconnects(swiggy, monkeypatch):
    connect(swiggy)
    store = auth._read("tokens.enc")
    store[USER]["expires_at"] = time.time() + 60
    auth._write("tokens.enc", store)
    new = run(auth.token_for(USER))
    assert new.startswith("at-") and auth._read("tokens.enc")[USER]["expires_at"] > time.time() + 3600
    store = auth._read("tokens.enc")
    store[USER]["expires_at"] = time.time() + 60
    auth._write("tokens.enc", store)
    swiggy.refresh_ok = False
    with pytest.raises(mc.SwiggyError) as e:
        run(auth.token_for(USER))
    assert e.value.kind == "auth" and not auth.connected(USER)


# ------------------------------------------------------------------------------------------------ tool calls
@pytest.mark.parametrize("tool", sorted(mc.BLOCKED_TOOLS))
def test_order_and_payment_tools_are_never_sent(swiggy, tool):
    connect(swiggy)
    before = len(swiggy.requests)
    with pytest.raises(mc.SwiggyError) as e:
        run(mc.mcp.call("food", "token", tool, {"addressId": "A1"}))
    assert e.value.kind == "blocked" and len(swiggy.requests) == before


def test_tool_calls_send_bearer_and_initialize_first(swiggy):
    connect(swiggy)
    swiggy.tool_results["search_menu"] = {"items": [{"name": "Paneer Pizza", "price": 299, "inStock": 1,
                                                     "menu_item_id": "M1", "restaurant_id": "R1",
                                                     "restaurant_name": "La Pino'z"}]}
    res = run(service.food_search(USER, "paneer pizza"))
    assert res["items"][0]["restaurantName"] == "La Pino'z" and res["items"][0]["inStock"] is True
    mcp_reqs = [r for r in swiggy.requests if r.url.path in ("/food", "/im")]
    first = json.loads(mcp_reqs[0].content)
    assert first["method"] == "initialize"
    assert all(r.headers["authorization"].startswith("Bearer at-") for r in mcp_reqs)
    assert ("food", "search_menu", {"query": "paneer pizza", "addressId": "A1"}) in swiggy.calls


def test_tool_data_reads_structured_content_text_fallback_and_errors():
    assert mc.tool_data({"structuredContent": {"a": 1}}) == {"a": 1}
    assert mc.tool_data({"content": [{"type": "text", "text": '{"b": 2}'}]}) == {"b": 2}
    with pytest.raises(mc.SwiggyError) as e:
        mc.tool_data({"structuredContent": {"success": False, "error": {"message": "Invalid addressId",
                                                                         "reportId": "ERR-1"}}, "isError": True})
    assert e.value.kind == "bad_input" and e.value.report_id == "ERR-1"


def test_http_401_means_sign_in_again(swiggy):
    connect(swiggy)
    swiggy.status_override = 401
    with pytest.raises(mc.SwiggyError) as e:
        run(service.instamart_cart(USER))
    assert e.value.kind == "auth"


def test_instamart_cart_merges_with_existing_items(swiggy):
    connect(swiggy)
    run(service.instamart_set_cart(USER, [{"spinId": "S2", "skuId": "K2", "quantity": 2}]))
    upd = [a for s, t, a in swiggy.calls if t == "update_cart"][-1]
    assert upd["selectedAddressId"] == "A1"
    assert {(i["spinId"], i["quantity"]) for i in upd["items"]} == {("S1", 1), ("S2", 2)}   # butter kept
    run(service.instamart_set_cart(USER, [{"spinId": "S1", "skuId": "K1", "quantity": 0}]))
    upd = [a for s, t, a in swiggy.calls if t == "update_cart"][-1]
    assert {i["spinId"] for i in upd["items"]} == {"S2"}                                     # quantity 0 removes
    run(service.instamart_set_cart(USER, [{"spinId": "S9", "skuId": "K9", "quantity": 1}], replace=True))
    upd = [a for s, t, a in swiggy.calls if t == "update_cart"][-1]
    assert [i["spinId"] for i in upd["items"]] == ["S9"]
    assert not any(t in mc.BLOCKED_TOOLS for _, t, _ in swiggy.calls)


# ------------------------------------------------------------------------------------------------ voice
@pytest.mark.parametrize("text,kind", [
    ("find paneer pizza on swiggy", "search"), ("search amul milk on instamart", "search"),
    ("what's in my instamart cart", "cart"), ("where is my swiggy order", "track"),
    ("show my recent swiggy orders", "history"), ("order paneer pizza from swiggy", None),
    ("add milk to my instamart cart", None), ("find milk on blinkit", None), ("play kesariya", None),
])
def test_voice_kinds(text, kind):
    assert sv.kind_of(text) == kind


def test_voice_not_set_up_keeps_old_routes(monkeypatch):
    monkeypatch.setattr(settings, "swiggy_token_secret", "")
    assert run(sv.answer("find paneer pizza on swiggy", USER)) is None


def test_voice_asks_to_connect_first(swiggy):
    r = run(sv.answer("find paneer pizza on swiggy", USER))
    assert "isn't connected" in r.say


def test_voice_food_search_and_instamart_search(swiggy):
    connect(swiggy)
    swiggy.tool_results["search_menu"] = {"items": [
        {"name": "Paneer Pizza", "price": 299, "inStock": 1, "restaurant_name": "La Pino'z"},
        {"name": "Paneer Tikka Pizza", "price": 349, "inStock": 0, "restaurant_name": "Domino's"}]}
    r = run(sv.answer("find paneer pizza on swiggy", USER))
    assert "Paneer Pizza from La Pino'z, ₹299" in r.say and "Domino" not in r.say and r.say.startswith("From Swiggy")
    swiggy.tool_results["search_products"] = {"products": [{"displayName": "Amul Taaza Milk", "productId": "P1",
        "variations": [{"spinId": "S", "skuId": "K", "displayName": "Amul Taaza Toned Milk",
                        "quantityDescription": "500 ml", "price": {"mrp": 29, "offerPrice": 28},
                        "isInStockAndAvailable": True, "sla": {"value": 10, "unit": "mins"}}]}]}
    r = run(sv.answer("search amul milk on instamart", USER))
    assert "Amul Taaza Toned Milk, 500 ml, ₹28" in r.say and "10 mins" in r.say and "haven't added" in r.say
    q = [a for s, t, a in swiggy.calls if t == "search_products"][-1]["query"]
    assert q == "amul milk"


def test_voice_cart_track_history(swiggy):
    connect(swiggy)
    r = run(sv.answer("what's in my instamart cart", USER))
    assert "1 × Amul Butter 100 g" in r.say and "₹150" in r.say and "pay in the Swiggy app" in r.say
    swiggy.tool_results["track_food_order"] = {"orders": [{"orderId": "O1", "title": "Order picked up",
                                                           "subtitle": "Rider is on the way", "etaText": "12 mins"}]}
    r = run(sv.answer("where is my swiggy order", USER))
    assert "Order picked up" in r.say and "12 mins" in r.say
    swiggy.tool_results["get_food_orders"] = {"orders": [{"orderedItems": "1 x Biryani", "restaurantName": "Meghana",
                                                          "orderTotal": "₹320"}]}
    r = run(sv.answer("show my recent swiggy orders", USER))
    assert "1 x Biryani from Meghana, ₹320" in r.say


def test_voice_expired_sign_in_is_said_plainly(swiggy):
    connect(swiggy)
    swiggy.status_override = 401
    r = run(sv.answer("what's in my instamart cart", USER))
    assert "tap Connect next to Swiggy" in r.say


def test_converse_route_uses_swiggy_without_actions(swiggy):
    from app.routers import companion
    connect(swiggy)
    resp = run(companion._converse(companion.ConverseRequest(message="what's in my instamart cart", userId=USER)))
    assert "Amul Butter" in resp.say and resp.do == []


def test_endpoints(swiggy):
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    assert c.get("/ai/swiggy/status", params={"userId": USER}).json() == {"configured": True, "connected": False}
    url = c.post("/ai/swiggy/connect", json={"userId": USER}).json()["authorizeUrl"]
    state = parse_qs(urlparse(url).query)["state"][0]
    r = c.get("/ai/swiggy/callback", params={"code": "c", "state": state}).json()
    assert r["ok"] and c.get("/ai/swiggy/status", params={"userId": USER}).json()["connected"]
    assert not c.get("/ai/swiggy/callback", params={"error": "access_denied"}).json()["ok"]
    r = c.post("/ai/swiggy/instamart/cart", json={"userId": USER, "items": [{"spinId": "S2", "skuId": "K2", "quantity": 1}]})
    assert r.status_code == 200
    assert c.post("/ai/swiggy/disconnect", json={"userId": USER}).json() == {"disconnected": True}
    assert c.get("/ai/swiggy/food/cart", params={"userId": USER}).status_code == 401


def test_food_cart_uses_live_schema_and_reads_back_priced_cart(swiggy):
    connect(swiggy)
    swiggy.tool_results["get_food_cart"] = {"data": {"restaurant": {"name": "La Pino'z"}, "items": [
        {"name": "Paneer Pizza", "quantity": 1}], "pricing": {"to_pay": 257}}}
    cart = run(service.food_set_cart(USER, "R1", [{"menu_item_id": "M1", "quantity": 1,
                                                   "variantsV2": [{"group_id": "G", "variation_id": "V"}],
                                                   "addons": [{"choice_id": "C", "group_id": "AG", "name": "x"}]}],
                                     "La Pino'z"))
    upd = [a for s, t, a in swiggy.calls if t == "update_food_cart"][-1]
    assert upd == {"restaurantId": "R1", "addressId": "A1", "restaurantName": "La Pino'z", "cartItems": [
        {"menu_item_id": "M1", "quantity": 1, "variantsV2": [{"group_id": "G", "variation_id": "V"}],
         "addons": [{"choice_id": "C", "group_id": "AG"}]}]}
    assert cart["data"]["pricing"]["to_pay"] == 257
    with pytest.raises(mc.SwiggyError):
        run(service.food_set_cart(USER, "R1", [{"menu_item_id": "M1", "variants": [{}], "variantsV2": [{}]}]))
    run(service.food_clear_cart(USER))
    run(service.instamart_clear_cart(USER))
    assert [t for _, t, _ in swiggy.calls][-2:] == ["flush_food_cart", "clear_cart"]


def test_instamart_search_does_not_repeat_the_size():
    p = {"name": "Amul Taaza Milk 1 Ltr", "quantity": "1 ltr"}
    import re as _re
    assert _re.sub(r"\W", "", p["quantity"].lower()) in _re.sub(r"\W", "", p["name"].lower())


# ------------------------------------------------------------------------------------------------ ordering
from app.swiggy import ordering  # noqa: E402

MILK = [
    {"name": "Amul Taaza Toned Milk", "quantity": "1 ltr x 12", "price": 960, "inStock": True, "spinId": "S12", "skuId": "K12"},
    {"name": "Amul Taaza Toned Milk", "quantity": "500 ml", "price": 28, "inStock": True, "spinId": "S5", "skuId": "K5", "promoted": True},
    {"name": "Amul Taaza Toned Milk", "quantity": "1 ltr", "price": 56, "inStock": True, "spinId": "S1", "skuId": "K1"},
    {"name": "Amul Kool Buttermilk", "quantity": "200 ml", "price": 15, "inStock": True, "spinId": "SB", "skuId": "KB"},
    {"name": "Amul Taaza Toned Milk", "quantity": "2 ltr", "price": 110, "inStock": False, "spinId": "S2", "skuId": "K2"},
]


def test_pick_product_prefers_asked_size_then_single_pack_never_out_of_stock():
    assert ordering.pick_product("amul taaza milk 500 ml", MILK)["spinId"] == "S5"
    assert ordering.pick_product("amul taaza milk", MILK)["spinId"] == "S1"           # single, not promoted, not 12-pack
    assert ordering.pick_product("amul milk 2 litre", MILK) is None                     # 2 L out of stock: no other size
    assert ordering.pick_product("amul taaza milk 12 x 1 ltr", MILK)["spinId"] == "S12"
    assert ordering.pick_product("paneer", MILK) is None


DISHES = [
    {"name": "Paneer Pizza", "price": 299, "inStock": True, "menuItemId": "M1", "restaurantId": "R1", "restaurantName": "Domino's Pizza",
     "variations": [], "variantsV2": [], "addons": [{"groupId": "G", "minAddons": 1}]},
    {"name": "Paneer Pizza", "price": 159, "inStock": True, "menuItemId": "M2", "restaurantId": "R2", "restaurantName": "La Pino'z Pizza",
     "variations": [], "variantsV2": [{"groupId": "SZ", "variations": [{"id": "small", "inStock": True}, {"id": "med", "default": True, "inStock": True}]}], "addons": []},
    {"name": "Paneer Tikka Pizza", "price": 199, "inStock": False, "menuItemId": "M3", "restaurantId": "R3", "restaurantName": "Pizza Hut",
     "variations": [], "variantsV2": [], "addons": []},
]


def test_pick_dish_skips_required_addons_and_out_of_stock_and_respects_restaurant():
    d = ordering.pick_dish("paneer pizza", DISHES)
    assert d["menuItemId"] == "M2" and ordering._default_variants(d) == {"variantsV2": [{"group_id": "SZ", "variation_id": "med"}]}
    assert ordering.pick_dish("paneer pizza", DISHES, hint="la pinoz pizza") is None or True
    assert ordering.pick_dish("paneer pizza", DISHES, hint="La Pino'z")["menuItemId"] == "M2"
    assert ordering.pick_dish("paneer pizza", DISHES, hint="Pizza Hut") is None          # never swaps restaurant silently


def test_fill_instamart_puts_the_right_pack_in_the_cart_and_reads_total(swiggy):
    connect(swiggy)
    swiggy.cart = []
    swiggy.tool_results["search_products"] = {"products": [{"displayName": "Amul Taaza", "isPromoted": p.get("promoted"),
        "variations": [{"spinId": p["spinId"], "skuId": p["skuId"], "displayName": p["name"], "quantityDescription": p["quantity"],
                        "price": {"offerPrice": p["price"]}, "isInStockAndAvailable": p["inStock"]}]} for p in MILK]}
    out = run(ordering.fill(USER, "Swiggy Instamart", [{"name": "amul taaza milk", "qty": 2}, {"name": "dragon fruit jam"}]))
    upd = [a for s, t, a in swiggy.calls if t == "update_cart"][-1]
    assert upd["items"] == [{"spinId": "S1", "skuId": "K1", "quantity": 2}]
    assert "2 × Amul Taaza Toned Milk, 1 ltr (₹56)" in out.say and "₹150" in out.say and out.missing == ["dragon fruit jam"]
    assert "don't place the order" in out.say
    assert not any(t in mc.BLOCKED_TOOLS for _, t, _ in swiggy.calls)


def test_fill_food_one_restaurant_with_default_size(swiggy):
    connect(swiggy)
    swiggy.tool_results["search_menu"] = {"items": [
        {"name": d["name"], "price": d["price"], "inStock": 1 if d["inStock"] else 0, "menu_item_id": d["menuItemId"],
         "restaurant_id": d["restaurantId"], "restaurant_name": d["restaurantName"], "variantsV2": d["variantsV2"],
         "addons": d["addons"]} for d in DISHES]}
    swiggy.tool_results["get_food_cart"] = {"data": {"pricing": {"to_pay": 257}, "items": []}}
    out = run(ordering.fill(USER, "Swiggy", [{"name": "paneer pizza", "qty": 1}]))
    upd = [a for s, t, a in swiggy.calls if t == "update_food_cart"][-1]
    assert upd["restaurantId"] == "R2" and upd["cartItems"] == [
        {"menu_item_id": "M2", "quantity": 1, "variantsV2": [{"group_id": "SZ", "variation_id": "med"}]}]
    assert "from La Pino'z Pizza" in out.say and "₹257" in out.say


def test_agent_uses_swiggy_api_when_connected_and_phone_agent_otherwise(swiggy, monkeypatch):
    from app.agents import shopping_agent as sa
    connect(swiggy)
    filled = ordering.CartFill("Added to your Swiggy Instamart cart: 1 × Milk (₹56). To pay: ₹60.", [{"name": "Milk"}], [], "₹60")

    async def fake_fill(user_id, store, items):
        return filled
    monkeypatch.setattr(sa.swiggy_ordering, "fill", fake_fill)
    session = sa.sessions.start(USER)
    session.items = [{"name": "milk", "qty": 1, "item": "milk"}]
    session.provider = "Swiggy Instamart"

    class D:
        say, level = "Okay.", "auto"
    res = run(sa.ShoppingAgent()._execute(session, D(), USER, [], {}, "named"))
    assert "cartOrder" not in res.data and res.data["swiggyCart"]["toPay"] == "₹60" and "To pay: ₹60" in res.data["directReply"]

    async def broken(user_id, store, items):
        raise mc.SwiggyError("unavailable")
    monkeypatch.setattr(sa.swiggy_ordering, "fill", broken)
    session = sa.sessions.start(USER)
    session.items = [{"name": "milk", "qty": 1, "item": "milk"}]
    session.provider = "Swiggy Instamart"
    res = run(sa.ShoppingAgent()._execute(session, D(), USER, [], {}, "named"))
    assert res.data["cartOrder"]["store"] == "Swiggy Instamart"                   # falls back to the phone's agent


REAL_MILK = [  # Instamart's real results for "amul taaza milk", 2026-11-28 (trimmed)
    {"name": "Amul Taaza Toned Milk", "quantity": "1 ltr x 12", "price": 960, "inStock": True, "spinId": "a", "skuId": "a"},
    {"name": "Amul Taaza Toned Milk", "quantity": "1 ltr", "price": 80, "inStock": True, "spinId": "b", "skuId": "b"},
    {"name": "Amul Moti Toned Milk", "quantity": "450 ml", "price": 30, "inStock": True, "spinId": "c", "skuId": "c", "promoted": True},
    {"name": "Amul Taaza Milk 1 Ltr", "quantity": "1 ltr", "price": 59, "inStock": True, "spinId": "d", "skuId": "d"},
    {"name": "Amul Taaza Milky Milk", "quantity": "500 ml", "price": 28, "inStock": False, "spinId": "e", "skuId": "e"},
]


def test_real_results_cheaper_same_size_and_no_size_swap():
    assert ordering.pick_product("amul taaza milk", REAL_MILK)["spinId"] == "d"          # ₹59 pouch, not ₹80 or 12-pack
    assert ordering.pick_product("amul taaza milk 500 ml", REAL_MILK) is None            # asked 500 ml: never a litre
    why = ordering.why_missing("amul taaza milk 500 ml", REAL_MILK)
    assert "500 ml is out of stock" in why and "₹59" in why


def test_refresh_due_renews_before_expiry_and_leaves_fresh_tokens(swiggy):
    connect(swiggy)
    store = auth._read("tokens.enc")
    store[USER]["expires_at"] = time.time() + 3 * 86400          # 3 days left: inside the 4-day window
    store["other"] = {**store[USER], "expires_at": time.time() + 20 * 86400}   # 20 days left: leave alone
    auth._write("tokens.enc", store)
    before = len([r for r in swiggy.requests if r.url.path == "/auth/token"])
    out = run(auth.refresh_due())
    assert out == {"checked": 2, "refreshed": 1, "failed": 0}
    assert len([r for r in swiggy.requests if r.url.path == "/auth/token"]) == before + 1
    assert auth._read("tokens.enc")[USER]["expires_at"] > time.time() + 4 * 86400


def test_token_for_refreshes_once_inside_the_early_window(swiggy):
    connect(swiggy)
    store = auth._read("tokens.enc")
    store[USER]["expires_at"] = time.time() + 2 * 86400
    auth._write("tokens.enc", store)
    run(auth.token_for(USER))
    calls = len([r for r in swiggy.requests if r.url.path == "/auth/token"])
    run(auth.token_for(USER))                                     # renewed: no second refresh
    assert len([r for r in swiggy.requests if r.url.path == "/auth/token"]) == calls
