"""Connecting a user's Swiggy account: OAuth 2.1 + PKCE (S256) with Dynamic Client Registration.

Endpoints from https://mcp.swiggy.com/.well-known/oauth-authorization-server and /builders/docs/start/authenticate.md:
  register  POST /auth/register   (RFC 7591; the docs don't list fields, so the standard ones are sent)
  authorize GET  /auth/authorize  response_type=code, client_id, redirect_uri, code_challenge(S256), state, scope=mcp:tools
  token     POST /auth/token      JSON {grant_type, code, code_verifier, redirect_uri} / {grant_type: refresh_token, ...}
The user signs in on Swiggy's own page (phone + OTP); AURA never sees their phone OTP.

Tokens are kept per AURA user, encrypted (Fernet, key from SWIGGY_TOKEN_SECRET) in app/data/swiggy/, which data_sync
backs up to the private Supabase bucket. Nothing here logs a token."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx
import structlog
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings
from app.swiggy.mcp_client import SwiggyError

logger = structlog.get_logger()

DATA = Path(__file__).resolve().parent.parent / "data" / "swiggy"
STATE_TTL_S = 1800           # a sign-in must finish within 30 minutes (phone + OTP can take a while)
# Swiggy's refresh token is the access token itself (seen live 2026-12-05), so once the access token expires it can't
# be refreshed. The first token lasts 5 days and a refreshed one 30, so refresh well before: when under 4 days are left
# (on use, on a schedule and when the server wakes; Render's free plan sleeps, so no single trigger is enough).
REFRESH_EARLY_S = 4 * 86400
_pending: dict[str, tuple[str, str, float]] = {}   # state -> (user_id, verifier, created)
_lock = threading.Lock()


def configured() -> bool:
    return bool(settings.swiggy_token_secret.strip() and settings.swiggy_redirect_uri.strip())


def _base() -> str:
    return settings.swiggy_mcp_base.rstrip("/")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def pkce() -> tuple[str, str]:
    verifier = _b64(secrets.token_bytes(32))
    return verifier, _b64(hashlib.sha256(verifier.encode()).digest())


# ------------------------------------------------------------------------------------------- encrypted storage
def _fernet() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.swiggy_token_secret.encode()).digest())
    return Fernet(key)


def _read(name: str) -> dict:
    path = DATA / name
    if not path.exists():
        return {}
    try:
        return json.loads(_fernet().decrypt(path.read_bytes()))
    except (InvalidToken, ValueError):
        logger.warning("swiggy_store_unreadable", file=name)   # secret changed: users connect again
        return {}


def _write(name: str, data: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = DATA / (name + ".tmp")
    tmp.write_bytes(_fernet().encrypt(json.dumps(data).encode()))
    tmp.replace(DATA / name)


# ------------------------------------------------------------------------------------------- client registration
async def _client_id(client: httpx.AsyncClient) -> str:
    redirect = settings.swiggy_redirect_uri.strip()
    with _lock:
        reg = _read("client.enc")
    if reg.get("redirect_uri") == redirect and reg.get("client_id") and reg.get("base") == _base():
        return reg["client_id"]
    body = {"client_name": "AURA", "redirect_uris": [redirect], "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none", "scope": "mcp:tools"}
    try:
        r = await client.post(f"{_base()}/auth/register", json=body)
    except httpx.HTTPError as exc:
        raise SwiggyError("unavailable", "Couldn't reach Swiggy sign-in.") from exc
    if r.status_code not in (200, 201):
        raise SwiggyError("failed", f"Swiggy refused AURA's registration (HTTP {r.status_code}): "
                                    f"{_oauth_error(r)}. The redirect address may need Swiggy's approval.")
    cid = (r.json() or {}).get("client_id")
    if not cid:
        raise SwiggyError("failed", "Swiggy's registration answer had no client_id.")
    with _lock:
        _write("client.enc", {"client_id": cid, "redirect_uri": redirect, "base": _base(), "at": int(time.time())})
    logger.info("swiggy_client_registered")
    return cid


def _oauth_error(r: httpx.Response) -> str:
    try:
        d = r.json()
        return str(d.get("error_description") or d.get("error") or "")[:160]
    except ValueError:
        return ""


# ------------------------------------------------------------------------------------------- sign-in flow
async def start(user_id: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """The Swiggy page to open for this user's sign-in."""
    if not configured():
        raise SwiggyError("failed", "Swiggy connection isn't set up on the server.")
    async with httpx.AsyncClient(timeout=20, transport=transport) as client:
        cid = await _client_id(client)
    verifier, challenge = pkce()
    state = secrets.token_urlsafe(24)
    now = time.time()
    with _lock:
        for s in [s for s, (_, _, t) in _pending.items() if now - t > STATE_TTL_S]:
            _pending.pop(s, None)
        _pending[state] = (user_id, verifier, now)
    q = {"response_type": "code", "client_id": cid, "redirect_uri": settings.swiggy_redirect_uri.strip(),
         "code_challenge": challenge, "code_challenge_method": "S256", "state": state, "scope": "mcp:tools"}
    return f"{_base()}/auth/authorize?{urlencode(q)}"


async def finish(code: str, state: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Swiggy sent the user back: trade the code for tokens. Returns the AURA user id."""
    with _lock:
        pending = _pending.pop(state or "", None)
    if not pending or time.time() - pending[2] > STATE_TTL_S:
        raise SwiggyError("bad_input", "This sign-in link has expired. Start connecting Swiggy again from AURA.")
    user_id, verifier, _ = pending
    async with httpx.AsyncClient(timeout=20, transport=transport) as client:
        cid = await _client_id(client)
        body = {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                "redirect_uri": settings.swiggy_redirect_uri.strip(), "client_id": cid}
        tok = await _token(client, body)
    _save(user_id, tok)
    logger.info("swiggy_connected")
    return user_id


async def _token(client: httpx.AsyncClient, body: dict) -> dict:
    try:
        r = await client.post(f"{_base()}/auth/token", json=body)
    except httpx.HTTPError as exc:
        raise SwiggyError("unavailable", "Couldn't reach Swiggy sign-in.") from exc
    if r.status_code == 400:
        raise SwiggyError("auth", f"Swiggy sign-in was refused: {_oauth_error(r)}")
    if r.status_code != 200:
        raise SwiggyError("unavailable", f"Swiggy sign-in failed (HTTP {r.status_code}).")
    d = r.json() or {}
    if not d.get("access_token"):
        raise SwiggyError("failed", "Swiggy didn't return a sign-in token.")
    return d


def _save(user_id: str, tok: dict) -> None:
    exp = tok.get("expires_in")
    entry = {"access_token": tok["access_token"], "refresh_token": tok.get("refresh_token"),
             "expires_at": time.time() + (float(exp) if isinstance(exp, (int, float)) else 432000),
             "scope": tok.get("scope"), "connected_at": int(time.time())}
    with _lock:
        store = _read("tokens.enc")
        old = store.get(user_id) or {}
        entry["connected_at"] = old.get("connected_at", entry["connected_at"])
        if not entry["refresh_token"]:
            entry["refresh_token"] = old.get("refresh_token")
        store[user_id] = entry
        _write("tokens.enc", store)


def connected(user_id: str | None) -> bool:
    if not user_id or not configured():
        return False
    with _lock:
        return bool(_read("tokens.enc").get(user_id))


def disconnect(user_id: str) -> bool:
    with _lock:
        store = _read("tokens.enc")
        had = store.pop(user_id, None) is not None
        if had:
            _write("tokens.enc", store)
    return had


async def token_for(user_id: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """A working access token for this user, refreshed when close to expiry. SwiggyError('auth') = connect again."""
    if not configured():
        raise SwiggyError("auth", "Swiggy connection isn't set up on the server.")
    with _lock:
        entry = _read("tokens.enc").get(user_id)
    if not entry:
        raise SwiggyError("auth", "Swiggy isn't connected.")
    if time.time() < entry["expires_at"] - REFRESH_EARLY_S:
        return entry["access_token"]
    if not entry.get("refresh_token"):
        raise SwiggyError("auth", "Swiggy sign-in expired.")
    async with httpx.AsyncClient(timeout=20, transport=transport) as client:
        try:
            tok = await _token(client, {"grant_type": "refresh_token", "refresh_token": entry["refresh_token"]})
        except SwiggyError as exc:
            if exc.kind == "auth":
                disconnect(user_id)   # refresh refused (invalid_grant): the user must sign in again
            raise
    _save(user_id, tok)
    return tok["access_token"]


async def refresh_due(*, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Refreshes every connected user whose token has under REFRESH_EARLY_S left. Counts only, never tokens."""
    if not configured():
        return {"checked": 0, "refreshed": 0, "failed": 0}
    with _lock:
        store = _read("tokens.enc")
    now = time.time()
    due = [u for u, e in store.items() if e.get("expires_at", 0) - now < REFRESH_EARLY_S]
    ok = failed = 0
    for user_id in due:
        try:
            await token_for(user_id, **({"transport": transport} if transport else {}))   # refreshes; disconnects only on a refused refresh
            ok += 1
        except SwiggyError:
            failed += 1
    if due:
        logger.info("swiggy_refresh_due", checked=len(store), refreshed=ok, failed=failed)
    return {"checked": len(store), "refreshed": ok, "failed": failed}
