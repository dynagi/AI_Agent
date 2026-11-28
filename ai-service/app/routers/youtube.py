"""YouTube video search for the phone: the exact video to open for "play X on YouTube". The phone does the playing."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.assistant import youtube

router = APIRouter(prefix="/ai/youtube", tags=["youtube"])


class SearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    latest: bool = False


@router.post("/search")
async def search(req: SearchRequest) -> dict:
    try:
        return (await youtube.search(req.query, req.latest)).to_dict()
    except youtube.YouTubeError as exc:
        # 503 with a short reason (not_configured | quota | bad_key | network | error): the phone falls back
        raise HTTPException(status_code=503, detail=exc.reason) from exc
