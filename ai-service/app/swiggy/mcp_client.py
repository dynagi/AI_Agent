"""A small MCP client for Swiggy's servers (streamable HTTP in stateless JSON mode: plain JSON responses, no
Mcp-Session-Id, every request carries its own Bearer token). Docs: /builders/docs/reference/protocol.md,
/builders/docs/build/read-tool-results.md, /builders/docs/reference/errors.md.

Safety: BLOCKED_TOOLS (placing orders, payments, bookings) are refused here, before any network call, whoever asks."""
from __future__ import annotations

import asyncio
import itertools
import json
import random

import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger()

SERVERS = {"food": "food", "instamart": "im"}

# never called by AURA: they place real orders or move money (the user pays in the Swiggy app)
BLOCKED_TOOLS = frozenset({
    "place_food_order", "checkout", "confirm_order", "check_payment_status", "get_payment_options",
    "book_table", "place_event_order",
})
# address changes are the user's to make in the Swiggy app
BLOCKED_TOOLS |= {"create_address", "delete_address"}

# MCP revision AURA speaks; the server negotiates (docs: 1.x SDKs speak the 2024/2025 revisions)
PROTOCOL_VERSION = "2025-06-18"
_ids = itertools.count(1)


class SwiggyError(Exception):
    """kind: auth (sign in again) | blocked | bad_input | busy | unavailable | failed"""

    def __init__(self, kind: str, message: str = "", report_id: str | None = None):
        super().__init__(f"{kind}: {message}" if message else kind)
        self.kind, self.message, self.report_id = kind, message, report_id


def tool_data(result: dict) -> dict:
    """structuredContent first; else the JSON in content[0].text; a {"success": false} envelope becomes an error."""
    data = result.get("structuredContent")
    if not isinstance(data, dict) or not data:
        data = {}
        for part in result.get("content") or []:
            if isinstance(part, dict) and part.get("type") == "text":
                try:
                    parsed = json.loads(part.get("text") or "")
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    data = parsed
                    break
    if data.get("success") is False or result.get("isError"):
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        msg = str(err.get("message") or data.get("message") or "Swiggy couldn't do that.")[:300]
        kind = "bad_input" if msg.startswith(("Invalid", "Missing")) else "failed"
        raise SwiggyError(kind, msg, err.get("reportId"))
    return data


class SwiggyMCP:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._ready: set[tuple[str, str]] = set()      # (server, token tail) that finished initialize

    def _url(self, server: str) -> str:
        return settings.swiggy_mcp_base.rstrip("/") + "/" + SERVERS.get(server, server)

    async def _rpc(self, client: httpx.AsyncClient, server: str, token: str, method: str, params: dict | None,
                   notify: bool = False) -> dict:
        body: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notify:
            body["id"] = next(_ids)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL_VERSION}
        try:
            r = await client.post(self._url(server), json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise SwiggyError("busy", "Swiggy took too long to answer.") from exc
        except httpx.HTTPError as exc:
            raise SwiggyError("unavailable", type(exc).__name__) from exc
        if r.status_code in (401, 419):
            raise SwiggyError("auth", "Swiggy sign-in expired.")
        if r.status_code == 403:
            raise SwiggyError("auth", "Swiggy didn't allow this for your sign-in.")
        if r.status_code == 429:
            raise SwiggyError("busy", r.headers.get("retry-after", ""))
        if r.status_code in (502, 503, 504) or r.status_code >= 500:
            raise SwiggyError("unavailable", f"HTTP {r.status_code}")
        if r.status_code == 400:
            raise SwiggyError("bad_input", "Swiggy rejected the request.")
        if notify or r.status_code == 202 or not r.content:
            return {}
        text = r.text
        if r.headers.get("content-type", "").startswith("text/event-stream"):
            # docs say JSON mode, but accept one SSE message too
            lines = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
            text = lines[-1] if lines else "{}"
        try:
            msg = json.loads(text)
        except ValueError as exc:
            raise SwiggyError("failed", "Swiggy's answer wasn't readable.") from exc
        if isinstance(msg, dict) and msg.get("error"):
            code = (msg["error"] or {}).get("code")
            text_ = str((msg["error"] or {}).get("message") or "")[:200]
            kind = {-32001: "auth", -32003: "auth", -32000: "busy", -32603: "unavailable"}.get(code, "failed")
            raise SwiggyError(kind, text_)
        return (msg or {}).get("result") or {}

    async def _ensure_init(self, client: httpx.AsyncClient, server: str, token: str) -> None:
        key = (server, token[-12:])
        if key in self._ready:
            return
        await self._rpc(client, server, token, "initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "AURA", "version": "1.0"}})
        await self._rpc(client, server, token, "notifications/initialized", None, notify=True)
        self._ready.add(key)

    async def list_tools(self, server: str, token: str) -> list[dict]:
        async with httpx.AsyncClient(timeout=20, transport=self._transport) as client:
            await self._ensure_init(client, server, token)
            res = await self._rpc(client, server, token, "tools/list", {})
        return res.get("tools") or []

    async def call(self, server: str, token: str, tool: str, args: dict | None = None, *, retries: int = 2) -> dict:
        if tool in BLOCKED_TOOLS:
            # the one hard rule: AURA never orders or pays
            logger.warning("swiggy_blocked_tool", tool=tool)
            raise SwiggyError("blocked", f"{tool} is not allowed: AURA stops at the cart.")
        delay = 0.5
        async with httpx.AsyncClient(timeout=25, transport=self._transport) as client:
            for attempt in range(retries + 1):
                try:
                    await self._ensure_init(client, server, token)
                    res = await self._rpc(client, server, token, "tools/call", {"name": tool, "arguments": args or {}})
                    data = tool_data(res)
                    logger.info("swiggy_tool", server=server, tool=tool, ok=True)   # no arguments, no token
                    return data
                except SwiggyError as exc:
                    # read-only/idempotent tools only reach here (ordering tools are blocked above)
                    if exc.kind not in ("busy", "unavailable") or attempt == retries:
                        logger.info("swiggy_tool", server=server, tool=tool, ok=False, kind=exc.kind)
                        raise
                    await asyncio.sleep(delay + random.random() * 0.2)
                    delay = min(delay * 2, 8)
        raise SwiggyError("unavailable")


mcp = SwiggyMCP()
