"""Swiggy account connection and Swiggy tools for the app (official Swiggy MCP). Search, carts, orders and tracking
only: placing orders and payments are blocked in app/swiggy/mcp_client.py."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.swiggy import auth, service
from app.swiggy.mcp_client import SwiggyError

router = APIRouter(prefix="/ai/swiggy", tags=["swiggy"])

_STATUS = {"auth": 401, "bad_input": 400, "blocked": 403, "busy": 429, "unavailable": 503, "failed": 502}


def _fail(exc: SwiggyError) -> HTTPException:
    return HTTPException(status_code=_STATUS.get(exc.kind, 502), detail={"kind": exc.kind, "message": exc.message})


class UserReq(BaseModel):
    userId: str = Field(min_length=1, max_length=100)


class SearchReq(UserReq):
    query: str = Field(min_length=1, max_length=200)


class CartItem(BaseModel):
    spinId: str = Field(min_length=1, max_length=80)
    skuId: str = Field(min_length=1, max_length=80)
    quantity: int = Field(ge=0, le=50)


class CartReq(UserReq):
    items: list[CartItem] = Field(min_length=1, max_length=30)
    replace: bool = False


@router.get("/status")
async def status(userId: str = Query(..., min_length=1)):
    return {"configured": auth.configured(), "connected": auth.connected(userId)}


@router.post("/connect")
async def connect(req: UserReq):
    try:
        return {"authorizeUrl": await auth.start(req.userId)}
    except SwiggyError as exc:
        raise _fail(exc) from exc


@router.get("/callback")
async def callback(code: str | None = None, state: str | None = None, error: str | None = None):
    """Swiggy sends the browser back here (via the backend's public /swiggy/callback)."""
    if error or not code or not state:
        return {"ok": False, "message": "Swiggy sign-in was cancelled or failed. You can try again from AURA."}
    try:
        await auth.finish(code, state)
    except SwiggyError as exc:
        return {"ok": False, "message": exc.message or "Swiggy sign-in didn't finish. Please try again from AURA."}
    return {"ok": True, "message": "Swiggy is connected to AURA. You can close this page and go back to AURA."}


@router.post("/disconnect")
async def disconnect(req: UserReq):
    return {"disconnected": auth.disconnect(req.userId)}


@router.post("/food/search")
async def food_search(req: SearchReq):
    try:
        return await service.food_search(req.userId, req.query)
    except SwiggyError as exc:
        raise _fail(exc) from exc


@router.post("/instamart/search")
async def instamart_search(req: SearchReq):
    try:
        return await service.instamart_search(req.userId, req.query)
    except SwiggyError as exc:
        raise _fail(exc) from exc


@router.get("/instamart/cart")
async def instamart_cart(userId: str = Query(..., min_length=1)):
    try:
        return await service.instamart_cart(userId)
    except SwiggyError as exc:
        raise _fail(exc) from exc


@router.post("/instamart/cart")
async def instamart_set_cart(req: CartReq):
    """Fill the Instamart cart (kept items are merged unless replace=true). Never checks out."""
    try:
        return await service.instamart_set_cart(req.userId, [i.model_dump() for i in req.items], replace=req.replace)
    except SwiggyError as exc:
        raise _fail(exc) from exc


class FoodCartReq(UserReq):
    restaurantId: str = Field(min_length=1, max_length=40)
    restaurantName: str | None = Field(default=None, max_length=120)
    items: list[dict] = Field(min_length=1, max_length=20)


@router.post("/food/cart")
async def food_set_cart(req: FoodCartReq):
    """Set the Swiggy food cart (one restaurant): items {menu_item_id, quantity, variants|variantsV2, addons}. Never orders."""
    try:
        return await service.food_set_cart(req.userId, req.restaurantId, req.items, req.restaurantName)
    except SwiggyError as exc:
        raise _fail(exc) from exc


@router.post("/cart/clear")
async def clear_cart(req: UserReq, kind: str = Query(..., pattern="^(food|instamart)$")):
    try:
        if kind == "food":
            return await service.food_clear_cart(req.userId)
        return await service.instamart_clear_cart(req.userId)
    except SwiggyError as exc:
        raise _fail(exc) from exc


@router.get("/food/cart")
async def food_cart(userId: str = Query(..., min_length=1)):
    try:
        return await service.food_cart(userId)
    except SwiggyError as exc:
        raise _fail(exc) from exc


@router.get("/orders")
async def orders(userId: str = Query(..., min_length=1), kind: str = Query("food", pattern="^(food|instamart)$"),
                 activeOnly: bool = False):
    try:
        if kind == "instamart":
            return {"orders": await service.instamart_orders(userId, activeOnly)}
        return {"orders": await service.food_orders(userId, activeOnly)}
    except SwiggyError as exc:
        raise _fail(exc) from exc


@router.get("/tools")
async def tools(userId: str = Query(..., min_length=1), server: str = Query("food", pattern="^(food|instamart)$")):
    """Swiggy's live tool list and input schemas, to confirm field shapes (e.g. the Food cart's items)."""
    try:
        return {"tools": await service.tool_schemas(userId, server)}
    except SwiggyError as exc:
        raise _fail(exc) from exc
