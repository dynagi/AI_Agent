"""Blinkit product search: providers, fallback, merging, pack sizes, unit prices, budgets, confidence, voice route.

Every provider is mocked (API.SH through httpx.MockTransport with its documented response shape; Parse.bot through an
injected fetcher, since its real API is unverified). No network: run with HTTPS_PROXY=http://127.0.0.1:9 to prove it."""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from app.assistant import blinkit_search as bs
from app.core.config import settings
from app.shopping import product_search as ps

KEY = "ash_live_TESTSECRET123"


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(settings, "apish_api_key", KEY)
    monkeypatch.setattr(settings, "apish_base_url", "https://api.api.sh")
    monkeypatch.setattr(settings, "product_search_latitude", "12.9716")
    monkeypatch.setattr(settings, "product_search_longitude", "77.5946")
    monkeypatch.setattr(settings, "product_search_timeout_s", 2.0)
    monkeypatch.setattr(settings, "product_search_cache_s", 900)
    monkeypatch.setattr(settings, "product_search_stale_minutes", 360)
    monkeypatch.setattr(settings, "product_search_max_calls_per_minute", 30)
    monkeypatch.setattr(settings, "product_search_fresh", False)


def item(id_, name, unit, price, *, brand=None, in_stock=True, mrp=None, **extra):
    """An API.SH search item, with the field names from https://api.sh/docs/blinkit-search."""
    return {"id": id_, "name": name, "brand": brand or name.split()[0], "unit": unit, "price": price,
            "mrp": mrp if mrp is not None else price, "currency": "INR", "in_stock": in_stock, "inventory": 5,
            "delivery_eta_minutes": 10, "sponsored": False, "url": f"https://blinkit.com/prn/x/prid/{id_}",
            "image": f"https://cdn.grofers.com/{id_}.png", **extra}


def apish(items=None, *, status=200, body=None, headers=None, seen=None, delay=0.0):
    async def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if delay:
            await asyncio.sleep(delay)
        if body is not None or status != 200:
            return httpx.Response(status, json=body if body is not None else {"success": False, "error": "x"},
                                  headers=headers or {})
        return httpx.Response(200, json={"query": "q", "latitude": "12.9716", "longitude": "77.5946",
                                         "count": len(items or []), "next_cursor": None, "items": items or [],
                                         "cached": False, "credits_used": 1})
    return ps.ApiShProvider(transport=httpx.MockTransport(handler))


def parsebot(products=None, *, calls=None, fail=False):
    async def fetch(query, location):
        if calls is not None:
            calls.append(query)
        if fail:
            raise RuntimeError("down")
        return [ps.Product(provider="", **p) for p in (products or [])]
    return ps.ParseBotProvider(fetcher=fetch)


def engine(primary, secondary=None):
    return ps.ProductSearch(primary, secondary, ps.OfficialBlinkitProvider())


def run(coro):
    return asyncio.run(coro)


def search(eng, query, **kw):
    return run(eng.search(ps.Ask(query=query, **kw)))


MILK = [item("1", "Amul Taaza Toned Milk", "1 ltr", 68), item("2", "Amul Taaza Toned Milk", "500 ml", 35),
        item("3", "Mother Dairy Toned Milk", "500 ml", 33, brand="Mother Dairy"),
        item("4", "Amul Kool Buttermilk", "200 ml", 15)]


# ------------------------------------------------------------------------------------------ quantities and matching
@pytest.mark.parametrize("text,amount,base", [
    ("1 ltr", 1000, "ml"), ("1000 ml", 1000, "ml"), ("1 L", 1000, "ml"), ("2 x 500 ml", 1000, "ml"),
    ("500 ml x 2", 1000, "ml"), ("1 kg", 1000, "g"), ("500 g", 500, "g"), ("6 pieces", 6, "pc"),
    ("1 dozen", 12, "pc"), ("half litre", 500, "ml"),
])
def test_parse_qty(text, amount, base):
    q = ps.parse_qty(text)
    assert q == ps.Qty(amount, base)


def test_parse_qty_unknown_stays_none():
    assert ps.parse_qty("Amul Taaza Toned Milk") is None
    assert ps.parse_qty("") is None


def test_query_matching_uses_whole_words():
    assert ps.matches_query("milk", "Amul Taaza Toned Milk")
    assert not ps.matches_query("milk", "Amul Kool Buttermilk")
    assert ps.matches_query("eggs", "Farm Fresh Egg")
    assert not ps.matches_query("amul milk", "Mother Dairy Milk")


# ------------------------------------------------------------------------------------------ API.SH adapter
def test_apish_request_follows_docs_and_maps_fields():
    seen = []
    out = search(engine(apish(MILK, seen=seen)), "milk")
    req = seen[0]
    assert req.url.host == "api.api.sh" and req.url.path == "/blinkit/v1/search"
    assert req.url.params["q"] == "milk"
    assert req.url.params["latitude"] == "12.9716" and req.url.params["longitude"] == "77.5946"
    assert req.headers["x-api-key"] == KEY
    li = out.listings[0]
    d = li.to_dict()
    assert d["productName"] == "Amul Taaza Toned Milk" and d["price"] == 68 and d["availability"] == "available"
    assert d["productUrl"].startswith("https://blinkit.com/") and d["sources"] == ["api_sh"]
    assert "raw" not in json.dumps(d)


def test_primary_success_does_not_call_secondary():
    calls = []
    out = search(engine(apish(MILK), parsebot([], calls=calls)), "milk")
    assert calls == [] and out.secondary_reason is None
    assert [r["provider"] for r in out.reports] == ["blinkit_official", "api_sh"]
    assert all("Buttermilk" not in li.name for li in out.listings)     # not what was asked for


def test_missing_fields_stay_none_never_invented():
    raw = {"id": "9", "name": "Loose Milk"}            # no price, unit, stock
    out = search(engine(apish([raw])), "milk")
    p = out.listings[0].main
    assert p.price is None and p.quantity is None and p.availability is None
    assert out.listings[0].confidence == "low"


# ------------------------------------------------------------------------------------------ fallback
def test_fallback_when_primary_fails():
    calls = []
    sec = parsebot([{"product_name": "Amul Taaza Milk", "quantity": "1 L", "price": 68, "brand": "Amul",
                     "availability": "available"}], calls=calls)
    out = search(engine(apish(status=502), sec), "milk")
    assert calls == ["milk"] and out.secondary_reason == "primary_error"
    assert out.listings[0].sources == ["parse_bot"] and out.listings[0].confidence == "moderate"


def test_fallback_when_primary_empty_or_irrelevant():
    calls = []
    out = search(engine(apish([]), parsebot([], calls=calls)), "milk")
    assert out.secondary_reason == "primary_empty" and calls == ["milk"]
    calls.clear()
    out = search(engine(apish([item("4", "Amul Kool Buttermilk", "200 ml", 15)]), parsebot([], calls=calls)), "milk")
    assert out.secondary_reason == "primary_no_match" and calls == ["milk"]


def test_fallback_when_primary_incomplete_and_secondary_fills_gaps():
    incomplete = [{"id": "1", "name": "Amul Taaza Toned Milk", "unit": "1 ltr"}]       # no price
    sec = parsebot([{"product_name": "Amul Taaza Toned Milk", "quantity": "1000 ml", "price": 68, "brand": "Amul"}])
    out = search(engine(apish(incomplete), sec), "milk")
    assert out.secondary_reason == "primary_incomplete"
    assert len(out.listings) == 1 and out.listings[0].price == 68          # merged, gap filled, no conflict


def test_both_providers_fail_reports_no_data():
    out = search(engine(apish(status=503), parsebot(fail=True)), "milk")
    assert not out.any_data and out.listings == []
    reply = run(bs.answer("find milk on blinkit", "u1", search=engine(apish(status=503), parsebot(fail=True))))
    assert reply.say == bs.FAILED


def test_secondary_blocked_is_reported_not_called():
    out = search(engine(apish(status=502), ps.ParseBotProvider()), "milk")
    rep = {r["provider"]: r for r in out.reports}
    assert rep["parse_bot"]["status"] == "blocked" and "could not be verified" in rep["parse_bot"]["detail"]
    assert rep["blinkit_official"]["status"] == "blocked"


def test_cross_verification_calls_both_on_request():
    calls = []
    out = search(engine(apish(MILK), parsebot([], calls=calls)), "milk", cross_verify=True)
    assert out.secondary_reason == "cross_verification" and calls == ["milk"]


# ------------------------------------------------------------------------------------------ merging and conflicts
def test_duplicates_across_providers_merge_but_pack_sizes_never_do():
    sec = parsebot([{"product_name": "Amul Taaza Milk", "quantity": "1000 ml", "price": 68, "brand": "Amul",
                     "availability": "available"},
                    {"product_name": "Amul Milk", "quantity": "500 ml", "price": 34, "brand": "Amul"}])
    out = search(engine(apish([item("1", "Amul Taaza Toned Milk", "1 ltr", 68)]), sec), "milk", cross_verify=True)
    one_litre = [li for li in out.listings if li.qty == ps.Qty(1000, "ml")]
    assert len(one_litre) == 1 and one_litre[0].sources == ["api_sh", "parse_bot"]
    assert one_litre[0].confidence == "high" and one_litre[0].price == 68
    assert any(li.qty == ps.Qty(500, "ml") and li.sources == ["parse_bot"] for li in out.listings)


def test_different_variants_do_not_merge():
    a = ps.Product("api_sh", "Amul Gold Milk", brand="Amul", quantity="1 L", price=72)
    b = ps.Product("parse_bot", "Amul Taaza Milk", brand="Amul", quantity="1 L", price=68)
    assert not ps.same_product(a, b)


def test_conflicting_prices_are_flagged_not_averaged():
    sec = parsebot([{"product_name": "Amul Taaza Toned Milk", "quantity": "1 L", "price": 66, "brand": "Amul"}])
    out = search(engine(apish([item("1", "Amul Taaza Toned Milk", "1 ltr", 68)]), sec), "milk", cross_verify=True)
    li = out.listings[0]
    assert li.price is None and li.price_conflict and li.confidence == "low"
    assert li.conflicts and "₹66 vs ₹68" in li.conflicts[0]
    say = bs._say_single(out, "milk")
    assert "price unclear (₹66 vs ₹68)" in say and "disagree" in say


def test_primary_self_conflict_triggers_secondary():
    calls = []
    dup = [item("1", "Amul Taaza Toned Milk", "1 ltr", 68), item("1", "Amul Taaza Toned Milk", "1 ltr", 70)]
    out = search(engine(apish(dup), parsebot([], calls=calls)), "milk")
    assert out.secondary_reason == "primary_conflict" and calls == ["milk"]


# ------------------------------------------------------------------------------------------ unit price, budget, rank
def test_unit_price_compares_different_pack_sizes():
    out = search(engine(apish(MILK)), "amul milk", cheapest=True)
    by_qty = {li.qty.amount: li for li in out.listings}
    assert by_qty[1000].unit_price == 68 and by_qty[500].unit_price == 70
    assert out.listings[0].qty.amount == 1000          # better value first


def test_requested_quantity_ranks_exact_pack_first_and_counts_packs():
    out = search(engine(apish(MILK)), "milk", qty=ps.Qty(1000, "ml"))
    assert out.listings[0].qty.amount == 1000
    half = next(li for li in out.listings if li.name.startswith("Mother"))
    assert ps.packs_needed(half, ps.Qty(1000, "ml")) == 2 and ps.cost_for_need(half, ps.Qty(1000, "ml")) == 66


def test_budget_filter_uses_cost_for_needed_quantity():
    out = search(engine(apish(MILK)), "milk", qty=ps.Qty(1000, "ml"), budget=67)
    names = [(li.name, li.quantity_text) for li in out.matching]
    assert names == [("Mother Dairy Toned Milk", "500 ml")]         # 2 x 33 = 66 fits; 68 and 2 x 35 don't
    assert out.over_budget == 2


def test_budget_excludes_unpriced_items_and_says_so():
    items = [item("1", "Amul Taaza Toned Milk", "1 ltr", 68), {"id": "2", "name": "Nandini Milk", "unit": "1 ltr"}]
    out = search(engine(apish(items)), "milk", budget=70)
    assert [li.name for li in out.matching] == ["Amul Taaza Toned Milk"] and out.unpriced == 1


def test_out_of_stock_ranks_last():
    items = [item("1", "Amul Taaza Toned Milk", "1 ltr", 60, in_stock=False), item("2", "Nandini Toned Milk", "1 ltr", 64)]
    out = search(engine(apish(items)), "milk", cheapest=True)
    assert out.listings[0].name == "Nandini Toned Milk"


# ------------------------------------------------------------------------------------------ confidence and freshness
def test_stale_data_is_low_confidence(monkeypatch):
    real_now = ps._now()
    out = search(engine(apish([item("1", "Amul Taaza Toned Milk", "1 ltr", 68)])), "milk")
    assert out.listings[0].confidence == "moderate"
    monkeypatch.setattr(ps, "_now", lambda: real_now + timedelta(hours=8))
    li = out.listings[0]
    ps.assess(li, True)
    assert li.confidence == "low" and any("hours old" in r for r in li.reasons)


# ------------------------------------------------------------------------------------------ location
def test_no_location_uses_provider_default_and_says_so(monkeypatch):
    monkeypatch.setattr(settings, "product_search_latitude", "")
    monkeypatch.setattr(settings, "product_search_longitude", "")
    seen = []
    out = search(engine(apish([item("1", "Amul Taaza Toned Milk", "1 ltr", 68)], seen=seen)), "milk")
    assert "latitude" not in seen[0].url.params and "longitude" not in seen[0].url.params
    assert out.listings[0].confidence == "low"
    assert "default area" in bs._say_single(out, "milk")


def test_location_override_per_request():
    seen = []
    eng = engine(apish(MILK, seen=seen))
    run(eng.search(ps.Ask(query="milk"), ps.Location("19.07", "72.87")))
    assert seen[0].url.params["latitude"] == "19.07" and seen[0].url.params["longitude"] == "72.87"


# ------------------------------------------------------------------------------------------ errors, timeouts, limits
@pytest.mark.parametrize("code,status", [(401, "unauthorized"), (402, "no_credits"), (403, "unauthorized"),
                                         (502, "error"), (503, "error")])
def test_provider_errors_never_leak_the_key(code, status):
    body = {"success": False, "error": f"bad key {KEY}"}
    out = search(engine(apish(status=code, body=body)), "milk")
    rep = out.reports[-1]
    assert rep["status"] == status and KEY not in json.dumps(out.to_dict())


def test_timeout_does_not_block(monkeypatch):
    monkeypatch.setattr(settings, "product_search_timeout_s", 0.2)
    calls = []
    out = search(engine(apish(MILK, delay=2), parsebot([{"product_name": "Amul Milk", "quantity": "1 L", "price": 68}],
                                                       calls=calls)), "milk")
    assert out.reports[1]["status"] == "timeout" and calls == ["milk"] and out.listings


def test_429_sets_cooldown_and_is_not_retried():
    seen = []
    prov = apish(status=429, headers={"retry-after": "30"}, seen=seen)
    eng = engine(prov)
    assert search(eng, "milk").reports[-1]["status"] == "rate_limited"
    assert search(eng, "bread").reports[-1]["status"] == "rate_limited"
    assert len(seen) == 1                                   # second call refused locally during the cooldown


def test_local_rate_limit(monkeypatch):
    monkeypatch.setattr(settings, "product_search_max_calls_per_minute", 2)
    seen = []
    eng = engine(apish(MILK, seen=seen))
    for q in ("milk", "amul milk", "toned milk"):
        search(eng, q)
    assert len(seen) == 2 and eng.primary.usage.rate_limited == 1


def test_cache_avoids_repeat_calls_and_usage_is_tracked():
    seen = []
    eng = engine(apish(MILK, seen=seen))
    search(eng, "milk")
    out = search(eng, "Milk")
    assert len(seen) == 1 and out.reports[-1]["fromCache"]
    st = eng.status()
    u = next(p for p in st["providers"] if p["key"] == "api_sh")["usage"]
    assert u["calls"] == 1 and u["cache_hits"] == 1 and u["credits_used"] == 1
    assert KEY not in json.dumps(st)


def test_no_key_means_disabled_and_old_routes_answer(monkeypatch):
    monkeypatch.setattr(settings, "apish_api_key", "")
    eng = ps.ProductSearch(ps.ApiShProvider(), ps.ParseBotProvider(), ps.OfficialBlinkitProvider())
    assert not eng.enabled
    assert run(bs.answer("find milk on blinkit", "u1", search=eng)) is None


# ------------------------------------------------------------------------------------------ voice route
def test_voice_parsing_examples():
    p = bs.plan("Find 1 litre of milk under ₹70 on Blinkit")
    assert p.mode == "single" and p.asks[0].query == "milk" and p.asks[0].qty == ps.Qty(1000, "ml") and p.budget == 70
    p = bs.plan("Compare Amul and Mother Dairy milk on Blinkit")
    assert p.mode == "compare" and [a.query for a in p.asks] == ["amul milk", "mother dairy milk"]
    p = bs.plan("Find eggs and bread under ₹150 combined on Blinkit")
    assert p.mode == "basket" and [a.query for a in p.asks] == ["eggs", "bread"] and p.budget == 150
    p = bs.plan("Blinkit pe 1 litre doodh dhoondo 70 rupaye se kam")
    assert p.asks[0].query == "milk" and p.budget == 70
    assert bs.plan("Find this product on Blinkit and check its price") is None
    assert bs.plan("verify the price of amul gold milk on blinkit").asks[0].cross_verify


@pytest.mark.parametrize("text", ["order milk from blinkit", "Blinkit se doodh order kar do", "add bread to my blinkit cart",
                                  "buy eggs on blinkit", "open blinkit", "find milk on zepto", "what is the price of milk"])
def test_orders_and_other_stores_are_not_taken(text):
    assert not bs.applies(text)


def test_voice_single_reply_is_honest_and_never_orders():
    r = run(bs.answer("find 1 litre milk on blinkit under ₹70", "u1", search=engine(apish(MILK))))
    assert "Amul Taaza Toned Milk" in r.say and "₹68" in r.say
    assert "haven't added anything to a cart" in r.say
    assert r.data["productSearch"][0]["results"]


def test_voice_compare_reply():
    items = {"amul milk": [item("1", "Amul Taaza Toned Milk", "1 ltr", 68)],
             "mother dairy milk": [item("3", "Mother Dairy Toned Milk", "500 ml", 33, brand="Mother Dairy")]}

    async def handler(request):
        return httpx.Response(200, json={"items": items[request.url.params["q"]], "cached": False, "credits_used": 1})
    eng = engine(ps.ApiShProvider(transport=httpx.MockTransport(handler)))
    r = run(bs.answer("compare amul and mother dairy milk on blinkit", "u1", search=eng))
    assert "Mother Dairy is cheaper per litre" in r.say


def test_voice_basket_budget_reply():
    items = {"eggs": [item("5", "Farm Eggs", "6 pieces", 60)], "bread": [item("6", "Harvest Gold Bread", "400 g", 50)]}

    async def handler(request):
        return httpx.Response(200, json={"items": items[request.url.params["q"]], "cached": False})
    eng = engine(ps.ApiShProvider(transport=httpx.MockTransport(handler)))
    r = run(bs.answer("find eggs and bread on blinkit under ₹150 combined", "u1", search=eng))
    assert "₹110 in all, within your ₹150" in r.say
    r = run(bs.answer("find eggs and bread on blinkit under ₹100 combined", "u1", search=eng))
    assert "₹10 over your ₹100" in r.say


def test_converse_routes_blinkit_search_without_actions(monkeypatch):
    from app.routers import companion
    eng = engine(apish(MILK))
    monkeypatch.setattr(ps, "_search", eng)
    resp = run(companion._converse(companion.ConverseRequest(message="find milk on blinkit", userId="u-test")))
    assert "Amul Taaza Toned Milk" in resp.say and resp.do == []


def test_shopping_agent_search_intent_uses_blinkit_tool(monkeypatch):
    from app.agents import shopping_agent as sa
    eng = engine(apish(MILK))
    monkeypatch.setattr(ps, "_search", eng)

    async def intent(self, message, memory):
        return {"intent": "search", "store": "Blinkit", "items": [{"name": "milk", "qty": 1}], "reorder_usual": False}
    monkeypatch.setattr(sa.ShoppingAgent, "_intent", intent)

    async def google(*a, **k):
        raise AssertionError("Google Shopping must not be called for a Blinkit search")
    monkeypatch.setattr(sa.shopping_service, "search_products", google)
    res = run(sa.ShoppingAgent().run("find milk on blinkit", {}))
    assert "Amul Taaza Toned Milk" in res.data["directReply"] and res.data["productSearch"]
    assert "cartOrder" not in res.data                                  # search never starts a cart


def test_shopping_agent_other_stores_keep_google_shopping(monkeypatch):
    from app.agents import shopping_agent as sa
    from app.services.shopping_service import ShoppingResult
    monkeypatch.setattr(ps, "_search", engine(apish(MILK)))

    async def intent(self, message, memory):
        return {"intent": "search", "store": "Amazon", "items": [{"name": "milk", "qty": 1}], "reorder_usual": False}
    monkeypatch.setattr(sa.ShoppingAgent, "_intent", intent)
    called = []

    async def google(q, max_results=6):
        called.append(q)
        return []
    monkeypatch.setattr(sa.shopping_service, "search_products", google)
    res = run(sa.ShoppingAgent().run("find milk on amazon", {}))
    assert called == ["milk"] and "productSearch" not in res.data


def test_sponsored_results_are_not_the_best_match():
    items = [item("9", "Milky Mist High Protein Milk", "3 x 250 ml", 234, sponsored=True),
             item("1", "Amul Taaza Toned Milk", "1 ltr", 61)]
    out = search(engine(apish(items)), "milk")
    assert out.listings[0].name == "Amul Taaza Toned Milk"
    assert out.listings[1].qty == ps.Qty(750, "ml")


def test_fetched_at_is_used_for_freshness():
    async def handler(request):
        return httpx.Response(200, json={"items": [item("1", "Amul Taaza Toned Milk", "1 ltr", 61)],
                                         "fetched_at": "2020-01-01T00:00:00Z", "cached": True})
    out = search(engine(ps.ApiShProvider(transport=httpx.MockTransport(handler))), "milk")
    li = out.listings[0]
    assert li.retrieved_at.startswith("2020-01-01") and li.confidence == "low"
    assert any("hours old" in r for r in li.reasons)
