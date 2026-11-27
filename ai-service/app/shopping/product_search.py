"""Blinkit product search across data providers: find products, compare prices fairly, say how sure we are.

    request -> orchestrator -> primary provider (API.SH)
                            -> secondary (Parse.bot) only when the primary failed, found nothing relevant, returned
                               incomplete or self-conflicting data, or the user asked to cross-verify
                            -> official Blinkit (disabled: no authorised public API exists)
            -> normalise -> merge duplicates (never across pack sizes) -> confidence -> rank -> AURA's reply

Search only. Nothing here touches a cart, an order or a payment: the phone's cart agent is a separate capability and
is only ever started by an explicit order the user confirms.

Provider status (verified 2026-11-27):
  * API.SH: documented at https://api.sh/docs/blinkit-search . GET https://api.api.sh/blinkit/v1/search with
    `q`, `latitude`, `longitude`, `cursor`; key in the `x-api-key` header; items carry id, name, brand, unit, price,
    mrp, currency, in_stock, inventory, delivery_eta_minutes, sponsored, url, image. Location is latitude/longitude
    only (no pincode parameter); without one it searches New Delhi.
  * Parse.bot: its Blinkit API pages returned 404, so no endpoint, auth or field names could be verified. The adapter
    exists (interface, config, tests with injected data) but its live calls are BLOCKED until docs are confirmed.
  * Official Blinkit: no public developer API; the adapter is permanently disabled unless authorised access exists.

Never invents data: a missing price, size or stock flag stays None and lowers the confidence instead.
"""
from __future__ import annotations

import asyncio
import math
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Awaitable, Callable

import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------------------------------------------
# quantities: "1 ltr" == "1000 ml"; "2 x 500 ml" == 1000 ml; "1 dozen" == 12 pieces
# ---------------------------------------------------------------------------------------------------------------
_UNIT_BASE = {
    "ml": ("ml", 1.0), "l": ("ml", 1000.0), "lt": ("ml", 1000.0), "ltr": ("ml", 1000.0), "ltrs": ("ml", 1000.0),
    "litre": ("ml", 1000.0), "litres": ("ml", 1000.0), "liter": ("ml", 1000.0), "liters": ("ml", 1000.0),
    "g": ("g", 1.0), "gm": ("g", 1.0), "gms": ("g", 1.0), "gram": ("g", 1.0), "grams": ("g", 1.0),
    "kg": ("g", 1000.0), "kgs": ("g", 1000.0), "kilo": ("g", 1000.0), "kilos": ("g", 1000.0),
    "kilogram": ("g", 1000.0), "kilograms": ("g", 1000.0),
    "pc": ("pc", 1.0), "pcs": ("pc", 1.0), "piece": ("pc", 1.0), "pieces": ("pc", 1.0), "unit": ("pc", 1.0),
    "units": ("pc", 1.0), "nos": ("pc", 1.0), "dozen": ("pc", 12.0),
}
_UNIT_RE = (r"(ml|ltrs|ltr|litres|litre|liters|liter|lt|l|kgs|kg|kilograms|kilogram|kilos|kilo|gms|gm|grams|gram|g|"
            r"pcs|pc|pieces|piece|units|unit|nos|dozen)")
SIZE_RE = re.compile(rf"(\d+(?:\.\d+)?)\s*{_UNIT_RE}(?![a-z])", re.I)
_MULTI_BEFORE = re.compile(rf"(\d+)\s*[x×]\s*(\d+(?:\.\d+)?)\s*{_UNIT_RE}(?![a-z])", re.I)
_MULTI_AFTER = re.compile(rf"(\d+(?:\.\d+)?)\s*{_UNIT_RE}\s*[x×]\s*(\d+)(?![\d.])", re.I)
_HALF = re.compile(r"\bhalf\s*(?:a\s+)?(litre|liter|ltr|kg|kilo)\b", re.I)
_BARE_DOZEN = re.compile(r"(?<!\d\s)(?<!\d)\b(?:a\s+)?dozen\b", re.I)
BASE_LABEL = {"ml": "litre", "g": "kg", "pc": "piece"}
BASE_PER = {"ml": 1000.0, "g": 1000.0, "pc": 1.0}


@dataclass(frozen=True)
class Qty:
    amount: float          # in the base unit: ml, g or pieces
    base: str              # "ml" | "g" | "pc"

    def same_as(self, other: "Qty | None") -> bool:
        return bool(other) and self.base == other.base and abs(self.amount - other.amount) <= 0.01 * max(self.amount, 1)

    def label(self) -> str:
        if self.base == "pc":
            return f"{self.amount:g} piece" + ("" if self.amount == 1 else "s")
        if self.amount >= 1000:
            return f"{self.amount / 1000:g} {'litre' if self.base == 'ml' else 'kg'}"
        return f"{self.amount:g} {self.base}"


def parse_qty(text: str | None) -> Qty | None:
    """The total quantity a pack/request describes; None when it says none (never guessed)."""
    t = (text or "").lower()
    if not t.strip():
        return None
    m = _MULTI_BEFORE.search(t)
    if m:
        base, mult = _UNIT_BASE[m.group(3).lower()]
        return Qty(int(m.group(1)) * float(m.group(2)) * mult, base)
    m = _MULTI_AFTER.search(t)
    if m:
        base, mult = _UNIT_BASE[m.group(2).lower()]
        return Qty(int(m.group(3)) * float(m.group(1)) * mult, base)
    m = SIZE_RE.search(t)
    if m:
        base, mult = _UNIT_BASE[m.group(2).lower()]
        return Qty(float(m.group(1)) * mult, base)
    m = _HALF.search(t)
    if m:
        base, mult = _UNIT_BASE[m.group(1).lower()]
        return Qty(0.5 * mult, base)
    if _BARE_DOZEN.search(t):
        return Qty(12.0, "pc")
    return None


def strip_sizes(text: str) -> str:
    t = _MULTI_BEFORE.sub(" ", text or "")
    t = _MULTI_AFTER.sub(" ", t)
    t = SIZE_RE.sub(" ", t)
    t = _HALF.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip()


_STOP = {"the", "a", "an", "and", "of", "with", "pack", "packet", "pouch", "bottle", "tetra", "carton", "jar", "box",
         "combo", "for", "in", "x"}


def tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", strip_sizes((text or "").lower())) if w not in _STOP}


def _stem(w: str) -> str:
    return w[:-2] if w.endswith("es") and len(w) > 4 else w[:-1] if w.endswith("s") and len(w) > 3 else w


def matches_query(query: str, name: str) -> bool:
    """Every meaningful word of the query is a whole word of the product name (plurals allowed): 'milk' is not
    'buttermilk' or 'milkshake'."""
    want = [w for w in tokens(query) if len(w) >= 3 and not w.isdigit()]
    have = {_stem(w) for w in tokens(name)}
    return bool(want) and all(_stem(w) in have for w in want)


# ---------------------------------------------------------------------------------------------------------------
# the one shape every provider returns
# ---------------------------------------------------------------------------------------------------------------
@dataclass
class Product:
    provider: str
    product_name: str
    brand: str | None = None
    quantity: str | None = None          # as the provider wrote it ("1 ltr")
    price: float | None = None
    mrp: float | None = None
    currency: str | None = None
    availability: str | None = None      # "available" | "out_of_stock" | None (unknown)
    image_url: str | None = None
    product_url: str | None = None
    product_id: str | None = None
    location: str | None = None
    retrieved_at: str | None = None      # ISO-8601, when we received it
    cached: bool | None = None           # the provider said it served this from its own cache
    sponsored: bool | None = None
    delivery_eta_minutes: int | None = None
    confidence: str = "provider-reported"
    raw: dict | None = field(default=None, repr=False)   # for debugging only; never sent to the user

    @property
    def qty(self) -> Qty | None:
        return parse_qty(self.quantity) or parse_qty(self.product_name)

    @property
    def complete(self) -> bool:
        return self.price is not None and self.qty is not None and bool(self.product_name)

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "raw"}
        return d


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    if isinstance(v, str):
        try:
            x = float(v.replace(",", "").replace("₹", "").strip())
            return x if math.isfinite(x) else None
        except ValueError:
            return None
    return None


def _str(v) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


# ---------------------------------------------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------------------------------------------
@dataclass
class Location:
    latitude: str | None = None
    longitude: str | None = None

    @property
    def is_set(self) -> bool:
        return bool(self.latitude and self.longitude)

    def label(self) -> str | None:
        return f"{self.latitude},{self.longitude}" if self.is_set else None


def configured_location() -> Location:
    lat, lon = settings.product_search_latitude.strip(), settings.product_search_longitude.strip()
    return Location(lat, lon) if lat and lon else Location()


@dataclass
class ProviderResponse:
    provider: str
    status: str                      # ok | empty | error | timeout | rate_limited | blocked | no_credits | unauthorized
    products: list[Product] = field(default_factory=list)
    detail: str = ""                 # safe to show: never contains a key or header
    elapsed_ms: int | None = None
    credits_used: float | None = None
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "ok" and bool(self.products)

    def report(self) -> dict:
        return {"provider": self.provider, "status": self.status, "products": len(self.products),
                "detail": self.detail, "elapsedMs": self.elapsed_ms, "creditsUsed": self.credits_used,
                "fromCache": self.from_cache}


class _Limiter:
    """At most `per_minute` calls in any rolling minute, plus a cooldown after the provider says 429."""

    def __init__(self) -> None:
        self.calls: deque[float] = deque()
        self.cool_until = 0.0

    def allow(self, per_minute: int) -> bool:
        now = time.monotonic()
        if now < self.cool_until:
            return False
        while self.calls and now - self.calls[0] > 60:
            self.calls.popleft()
        if per_minute > 0 and len(self.calls) >= per_minute:
            return False
        self.calls.append(now)
        return True

    def cool(self, seconds: float) -> None:
        self.cool_until = time.monotonic() + max(1.0, min(seconds, 300.0))


@dataclass
class Usage:
    calls: int = 0
    ok: int = 0
    empty: int = 0
    errors: int = 0
    timeouts: int = 0
    rate_limited: int = 0
    cache_hits: int = 0
    total_ms: int = 0
    credits_used: float = 0.0
    last_status: str | None = None
    last_error: str | None = None

    def to_dict(self) -> dict:
        avg = round(self.total_ms / self.calls) if self.calls else None
        return {**self.__dict__, "avgMs": avg, "creditsRemaining": None}   # remaining: not exposed by any provider


class SearchProvider:
    key: str = ""
    name: str = ""
    role: str = "secondary"

    def __init__(self) -> None:
        self.usage = Usage()
        self._limiter = _Limiter()
        self._cache: dict[tuple, tuple[float, ProviderResponse]] = {}

    # --- what each adapter implements ---
    def blocked_reason(self) -> str | None:
        """Why live calls can't be made (no key, unverified API...), or None when they can."""
        return None

    async def _fetch(self, query: str, location: Location) -> ProviderResponse:
        raise NotImplementedError

    # --- shared: blocking, rate limits, timeouts, caching, usage ---
    @property
    def available(self) -> bool:
        return self.blocked_reason() is None

    async def search(self, query: str, location: Location) -> ProviderResponse:
        blocked = self.blocked_reason()
        if blocked:
            return ProviderResponse(self.key, "blocked", detail=blocked)
        ck = (query.strip().lower(), location.latitude, location.longitude)
        hit = self._cache.get(ck)
        if hit and time.monotonic() - hit[0] < settings.product_search_cache_s:
            self.usage.cache_hits += 1
            r = hit[1]
            return ProviderResponse(r.provider, r.status, list(r.products), r.detail, 0, 0.0, from_cache=True)
        if not self._limiter.allow(settings.product_search_max_calls_per_minute):
            self.usage.rate_limited += 1
            return ProviderResponse(self.key, "rate_limited", detail="Too many searches in the last minute; not called.")
        t0 = time.monotonic()
        try:
            resp = await asyncio.wait_for(self._fetch(query, location), timeout=settings.product_search_timeout_s)
        except asyncio.TimeoutError:
            resp = ProviderResponse(self.key, "timeout", detail=f"No answer within {settings.product_search_timeout_s:g} s.")
        except Exception as exc:   # an adapter bug or network error must not break AURA's reply
            resp = ProviderResponse(self.key, "error", detail=f"{type(exc).__name__}")
        resp.elapsed_ms = int((time.monotonic() - t0) * 1000)
        u = self.usage
        u.calls += 1
        u.total_ms += resp.elapsed_ms
        u.credits_used += resp.credits_used or 0.0
        u.last_status = resp.status
        if resp.status == "ok":
            u.ok += 1
        elif resp.status == "empty":
            u.empty += 1
        elif resp.status == "timeout":
            u.timeouts += 1
        elif resp.status == "rate_limited":
            u.rate_limited += 1
        else:
            u.errors += 1
            u.last_error = resp.detail[:120]
        if resp.status in ("ok", "empty"):
            self._cache[ck] = (time.monotonic(), resp)
        logger.info("product_search_call", provider=self.key, status=resp.status, ms=resp.elapsed_ms,
                    products=len(resp.products))   # no query text, no key
        return resp


class ApiShProvider(SearchProvider):
    """API.SH Blinkit search (https://api.sh/docs/blinkit-search). Fields mapped exactly as documented."""
    key, name, role = "api_sh", "API.SH", "primary"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        super().__init__()
        self._transport = transport

    def blocked_reason(self) -> str | None:
        return None if settings.apish_api_key.strip() else "APISH_API_KEY is not set."

    def _scrub(self, text: str) -> str:
        key = settings.apish_api_key.strip()
        return text.replace(key, "***") if key else text

    async def _fetch(self, query: str, location: Location) -> ProviderResponse:
        params: dict[str, str] = {"q": query}
        if location.is_set:
            params["latitude"], params["longitude"] = location.latitude, location.longitude
        if settings.product_search_fresh:
            params["fresh"] = "1"
        url = settings.apish_base_url.rstrip("/") + "/blinkit/v1/search"
        async with httpx.AsyncClient(timeout=settings.product_search_timeout_s, transport=self._transport) as client:
            r = await client.get(url, params=params, headers={"x-api-key": settings.apish_api_key.strip()})
        if r.status_code != 200:
            try:
                msg = str((r.json() or {}).get("error") or "")
            except ValueError:
                msg = ""
            msg = self._scrub(msg)[:120]
            if r.status_code == 429:
                try:
                    self._limiter.cool(float(r.headers.get("retry-after", "60")))
                except ValueError:
                    self._limiter.cool(60)
                return ProviderResponse(self.key, "rate_limited", detail=f"HTTP 429 {msg}".strip())
            status = {401: "unauthorized", 403: "unauthorized", 402: "no_credits", 404: "empty"}.get(r.status_code, "error")
            return ProviderResponse(self.key, status, detail=f"HTTP {r.status_code} {msg}".strip())
        try:
            data = r.json()
        except ValueError:
            return ProviderResponse(self.key, "error", detail="Response was not JSON.")
        if not isinstance(data, dict):
            return ProviderResponse(self.key, "error", detail="Unexpected response shape.")
        # `fetched_at` (seen in live responses, 2026-11-27): when Blinkit was actually read, which matters when API.SH
        # answers from its 24 h cache; our own receive time only when it's missing or unreadable
        now = _now().isoformat()
        fetched = _str(data.get("fetched_at"))
        if fetched:
            try:
                datetime.fromisoformat(fetched.replace("Z", "+00:00"))
                now = fetched.replace("Z", "+00:00")
            except ValueError:
                pass
        loc = None
        if _str(str(data.get("latitude") or "")) and _str(str(data.get("longitude") or "")):
            loc = f"{data.get('latitude')},{data.get('longitude')}"
        cached = data.get("cached") if isinstance(data.get("cached"), bool) else None
        products = []
        for it in data.get("items") or []:
            if not isinstance(it, dict) or not _str(it.get("name")):
                continue
            stock = it.get("in_stock")
            eta = it.get("delivery_eta_minutes")
            products.append(Product(
                provider=self.key, product_name=_str(it.get("name")), brand=_str(it.get("brand")),
                quantity=_str(it.get("unit")), price=_num(it.get("price")), mrp=_num(it.get("mrp")),
                currency=_str(it.get("currency")),
                availability="available" if stock is True else "out_of_stock" if stock is False else None,
                image_url=_str(it.get("image")), product_url=_str(it.get("url")),
                product_id=str(it["id"]) if it.get("id") not in (None, "") else None,
                location=loc, retrieved_at=now, cached=cached,
                sponsored=it.get("sponsored") if isinstance(it.get("sponsored"), bool) else None,
                delivery_eta_minutes=int(eta) if isinstance(eta, (int, float)) and not isinstance(eta, bool) else None,
                raw=it))
        credits = _num(data.get("credits_used"))
        return ProviderResponse(self.key, "ok" if products else "empty", products, credits_used=credits)


Fetcher = Callable[[str, Location], Awaitable[list[Product]]]


class ParseBotProvider(SearchProvider):
    """Parse.bot (secondary). Its Blinkit API documentation could not be verified (the marketplace and docs pages
    returned 404 on 2026-11-27), so no endpoint, auth scheme or field mapping is written here: live calls stay blocked.
    `fetcher` lets tests (and, later, a verified implementation) supply already-normalised products."""
    key, name, role = "parse_bot", "Parse.bot", "secondary"
    UNVERIFIED = ("Live Parse.bot integration is blocked: its Blinkit API documentation could not be verified, so no "
                  "endpoint is called.")

    def __init__(self, fetcher: Fetcher | None = None) -> None:
        super().__init__()
        self._fetcher = fetcher

    def blocked_reason(self) -> str | None:
        return None if self._fetcher else self.UNVERIFIED

    async def _fetch(self, query: str, location: Location) -> ProviderResponse:
        assert self._fetcher is not None
        products = await self._fetcher(query, location)
        now = _now().isoformat()
        for p in products:
            p.provider = self.key
            p.retrieved_at = p.retrieved_at or now
        return ProviderResponse(self.key, "ok" if products else "empty", products)


class OfficialBlinkitProvider(SearchProvider):
    """Blinkit publishes no public developer API. Disabled unless authorised partner access is verified and an
    adapter written against its real documentation."""
    key, name, role = "blinkit_official", "Blinkit (official)", "official"

    def blocked_reason(self) -> str | None:
        return "No authorised official Blinkit API is available; this adapter is disabled."


# ---------------------------------------------------------------------------------------------------------------
# merging duplicates, conflicts, confidence
# ---------------------------------------------------------------------------------------------------------------
PRICE_TOLERANCE = 0.5      # rupees: listings within this are "the same price"


def _brand(p: Product) -> str | None:
    return re.sub(r"[^a-z0-9]", "", p.brand.lower()) if p.brand else None


def same_product(a: Product, b: Product) -> bool:
    """Same brand, same pack size, same product words. Different pack sizes are never the same product."""
    if a.product_id and b.product_id and a.provider == b.provider:
        return a.product_id == b.product_id
    qa, qb = a.qty, b.qty
    if not qa or not qb or not qa.same_as(qb):
        return False
    ba, bb = _brand(a), _brand(b)
    if ba and bb and ba != bb:
        return False
    ta, tb = tokens(a.product_name), tokens(b.product_name)
    if not ta or not tb:
        return False
    small, large = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    jaccard = len(ta & tb) / len(ta | tb)
    return small <= large or jaccard >= 0.75


@dataclass
class Listing:
    """One real product, possibly seen by several providers."""
    offers: list[Product]
    conflicts: list[str] = field(default_factory=list)
    confidence: str = "low"
    reasons: list[str] = field(default_factory=list)

    @property
    def main(self) -> Product:
        return max(self.offers, key=lambda p: (p.complete, p.provider == "api_sh", len(p.product_name)))

    @property
    def name(self) -> str:
        return self.main.product_name

    @property
    def brand(self) -> str | None:
        return next((p.brand for p in self.offers if p.brand), None)

    @property
    def qty(self) -> Qty | None:
        return next((p.qty for p in self.offers if p.qty), None)

    @property
    def quantity_text(self) -> str | None:
        return next((p.quantity for p in self.offers if p.quantity), None) or (self.qty.label() if self.qty else None)

    @property
    def prices(self) -> dict[str, float]:
        return {p.provider: p.price for p in self.offers if p.price is not None}

    @property
    def all_prices(self) -> list[float]:
        """Every price any record reported (one provider can list the same product twice)."""
        return [p.price for p in self.offers if p.price is not None]

    @property
    def price(self) -> float | None:
        """A single price only when every record that reported one agrees (within ₹0.50: the lowest is quoted)."""
        vals = self.all_prices
        if not vals or max(vals) - min(vals) > PRICE_TOLERANCE:
            return None
        return min(vals)

    @property
    def price_conflict(self) -> bool:
        vals = self.all_prices
        return bool(vals) and max(vals) - min(vals) > PRICE_TOLERANCE

    @property
    def availability(self) -> str | None:
        seen = {p.availability for p in self.offers if p.availability}
        return seen.pop() if len(seen) == 1 else ("conflicting" if seen else None)

    @property
    def unit_price(self) -> float | None:
        q, p = self.qty, self.price
        if q is None or p is None or q.amount <= 0:
            return None
        return round(p / (q.amount / BASE_PER[q.base]), 2)

    @property
    def unit_label(self) -> str | None:
        return BASE_LABEL[self.qty.base] if self.qty else None

    @property
    def sources(self) -> list[str]:
        return sorted({p.provider for p in self.offers})

    @property
    def product_url(self) -> str | None:
        return next((p.product_url for p in self.offers if p.product_url), None)

    @property
    def retrieved_at(self) -> str | None:
        times = [p.retrieved_at for p in self.offers if p.retrieved_at]
        return min(times) if times else None

    def to_dict(self) -> dict:
        m = self.main
        return {
            "productName": self.name, "brand": self.brand, "quantity": self.quantity_text,
            "price": self.price, "prices": self.prices, "mrp": m.mrp, "currency": m.currency or "INR",
            "unitPrice": self.unit_price, "unitPricePer": self.unit_label, "availability": self.availability,
            "imageUrl": next((p.image_url for p in self.offers if p.image_url), None), "productUrl": self.product_url,
            "productId": m.product_id, "sponsored": m.sponsored, "deliveryEtaMinutes": m.delivery_eta_minutes,
            "sources": self.sources, "retrievedAt": self.retrieved_at, "cached": any(p.cached for p in self.offers),
            "confidence": self.confidence, "confidenceReasons": self.reasons, "conflicts": self.conflicts,
            "offers": [p.to_dict() for p in self.offers],
        }


def merge(products: list[Product]) -> list[Listing]:
    """Duplicates (same id from one provider, or same brand+size+name across providers) become one listing that keeps
    every source record. Order follows first appearance (the primary provider's own ranking)."""
    listings: list[Listing] = []
    for p in products:
        for li in listings:
            if any(same_product(p, o) for o in li.offers):
                li.offers.append(p)
                break
        else:
            listings.append(Listing([p]))
    return listings


def _age_minutes(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (_now() - t).total_seconds() / 60


def assess(li: Listing, location_set: bool) -> None:
    """high: several providers agree on a complete, fresh product; moderate: one provider, complete and fresh;
    low: incomplete, stale, conflicting, or priced for a location that isn't the user's."""
    reasons: list[str] = []
    conflicts: list[str] = []
    if li.price_conflict:
        vals = sorted(set(li.all_prices))
        conflicts.append("price: " + " vs ".join(f"₹{v:g}" for v in vals))
    if li.availability == "conflicting":
        conflicts.append("availability")
    providers = {p.provider for p in li.offers}
    if len(providers) == 1 and len(li.offers) > 1 and li.price_conflict:
        reasons.append("the same provider listed it twice at different prices")
    if li.price is None and not li.price_conflict:
        reasons.append("no price returned")
    if li.qty is None:
        reasons.append("pack size not returned")
    age = _age_minutes(li.retrieved_at)
    stale = age is not None and age > settings.product_search_stale_minutes
    if stale:
        reasons.append(f"data is {age / 60:.0f} hours old")
    if not location_set:
        reasons.append("no delivery location set, so this is the provider's default area")
    li.conflicts = conflicts
    if conflicts:
        reasons.insert(0, "sources disagree on " + "; ".join(conflicts))
    if conflicts or li.price is None or li.qty is None or stale or not location_set:
        li.confidence = "low"
    elif len(providers) >= 2:
        li.confidence = "high"
        reasons.append("matching product, size and price from " + " and ".join(sorted(providers)))
    else:
        li.confidence = "moderate"
        reasons.append("complete data from one provider")
    li.reasons = reasons


# ---------------------------------------------------------------------------------------------------------------
# ranking for what the user asked
# ---------------------------------------------------------------------------------------------------------------
@dataclass
class Ask:
    query: str                       # sent to the provider: product words, brand kept, sizes removed
    qty: Qty | None = None           # the quantity the user needs
    budget: float | None = None      # rupees, for this item
    cheapest: bool = False
    cross_verify: bool = False


def packs_needed(li: Listing, need: Qty | None) -> int | None:
    q = li.qty
    if need is None or q is None or q.base != need.base or q.amount <= 0:
        return None
    return max(1, math.ceil(need.amount / q.amount - 1e-9))


def cost_for_need(li: Listing, need: Qty | None) -> float | None:
    n = packs_needed(li, need)
    return None if n is None or li.price is None else round(n * li.price, 2)


def rank(listings: list[Listing], ask: Ask) -> list[Listing]:
    """Exact pack first (when a size was asked), in stock before unknown before out of stock, then the cheapest for
    the quantity needed (unit price when no size was asked). Without a size, budget or 'cheapest', the provider's own
    order is kept (it reflects the store's relevance), except that paid (sponsored) placements go after the rest:
    live Blinkit results put ads first, and an ad is not the best match."""
    pos = {id(li): i for i, li in enumerate(listings)}
    stock = {"available": 0, None: 1, "conflicting": 1, "out_of_stock": 2}
    price_driven = ask.cheapest or ask.budget is not None or ask.qty is not None

    def key(li: Listing):
        exact = 0 if not ask.qty or (li.qty and ask.qty.same_as(li.qty)) else 1
        cost = price = 0.0
        if price_driven:
            c = cost_for_need(li, ask.qty) if ask.qty else li.unit_price
            cost = c if c is not None else math.inf
            price = li.price if li.price is not None else math.inf
        sponsored = 1 if (not price_driven and any(p.sponsored for p in li.offers)) else 0
        return (exact, stock.get(li.availability, 1), cost, price, sponsored, pos[id(li)])
    return sorted(listings, key=key)


def within_budget(li: Listing, ask: Ask) -> bool:
    if ask.budget is None:
        return True
    cost = cost_for_need(li, ask.qty) if ask.qty else li.price
    return cost is not None and cost <= ask.budget + 1e-9


# ---------------------------------------------------------------------------------------------------------------
# orchestrator
# ---------------------------------------------------------------------------------------------------------------
@dataclass
class Outcome:
    ask: Ask
    listings: list[Listing]                    # relevant, merged, assessed, ranked (budget not applied)
    reports: list[dict]
    secondary_reason: str | None
    location: Location
    over_budget: int = 0
    unpriced: int = 0

    @property
    def any_data(self) -> bool:
        return any(r["status"] in ("ok", "empty") for r in self.reports)

    @property
    def matching(self) -> list[Listing]:
        return [li for li in self.listings if within_budget(li, self.ask)]

    def to_dict(self) -> dict:
        return {"query": self.ask.query, "quantity": self.ask.qty.label() if self.ask.qty else None,
                "budget": self.ask.budget, "location": self.location.label(), "locationSet": self.location.is_set,
                "secondaryReason": self.secondary_reason, "providers": self.reports,
                "results": [li.to_dict() for li in self.matching], "overBudget": self.over_budget,
                "unpriced": self.unpriced, "liveDataAvailable": self.any_data}


class ProductSearch:
    def __init__(self, primary: SearchProvider, secondary: SearchProvider | None = None,
                 official: SearchProvider | None = None) -> None:
        self.primary, self.secondary, self.official = primary, secondary, official

    @property
    def enabled(self) -> bool:
        """Usable at all: some provider can make live calls."""
        return any(p and p.available for p in (self.official, self.primary, self.secondary))

    def providers(self) -> list[SearchProvider]:
        return [p for p in (self.primary, self.secondary, self.official) if p]

    def status(self) -> dict:
        return {"enabled": self.enabled, "location": configured_location().label(),
                "providers": [{"key": p.key, "name": p.name, "role": p.role, "available": p.available,
                               "blockedReason": p.blocked_reason(), "usage": p.usage.to_dict()}
                              for p in self.providers()]}

    @staticmethod
    def _problem(resp: ProviderResponse, ask: Ask) -> str | None:
        """Why the primary's answer isn't enough on its own, or None."""
        if resp.status not in ("ok", "empty"):
            return f"primary_{resp.status}"
        relevant = [p for p in resp.products if matches_query(ask.query, p.product_name)]
        if not relevant:
            return "primary_empty" if not resp.products else "primary_no_match"
        incomplete = sum(1 for p in relevant if not p.complete)
        if incomplete * 2 > len(relevant):
            return "primary_incomplete"
        for li in merge(relevant):
            if li.price_conflict:
                return "primary_conflict"
        return None

    async def search(self, ask: Ask, location: Location | None = None) -> Outcome:
        loc = location if location is not None else configured_location()
        reports: list[dict] = []
        gathered: list[Product] = []
        reason: str | None = None

        # an authorised official integration would be asked first; today it is always disabled
        first = self.official if (self.official and self.official.available) else self.primary
        if self.official and not self.official.available:
            reports.append({"provider": self.official.key, "status": "blocked", "products": 0,
                            "detail": self.official.blocked_reason(), "elapsedMs": None, "creditsUsed": None,
                            "fromCache": False})
        resp = await first.search(ask.query, loc)
        reports.append(resp.report())
        gathered += resp.products
        reason = self._problem(resp, ask)
        if reason is None and ask.cross_verify:
            reason = "cross_verification"
        if reason and self.secondary:
            if self.secondary.available:
                second = await self.secondary.search(ask.query, loc)
                reports.append(second.report())
                gathered += second.products
            else:
                reports.append({"provider": self.secondary.key, "status": "blocked", "products": 0,
                                "detail": self.secondary.blocked_reason(), "elapsedMs": None, "creditsUsed": None,
                                "fromCache": False})

        relevant = [p for p in gathered if matches_query(ask.query, p.product_name)]
        listings = merge(relevant)
        for li in listings:
            assess(li, loc.is_set)
        listings = rank(listings, ask)
        over = sum(1 for li in listings if ask.budget is not None and not within_budget(li, ask)
                   and (cost_for_need(li, ask.qty) if ask.qty else li.price) is not None)
        unpriced = sum(1 for li in listings if li.price is None)
        return Outcome(ask, listings, reports, reason, loc, over, unpriced)


_search: ProductSearch | None = None


def get_search() -> ProductSearch:
    global _search
    if _search is None:
        _search = ProductSearch(ApiShProvider(), ParseBotProvider(), OfficialBlinkitProvider())
    return _search
