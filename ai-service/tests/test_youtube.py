"""YouTube search ranking and errors, with the Data API mocked (no network, no quota)."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.assistant import youtube as yt
from app.core.config import settings

KEY = "AIzaTESTKEY0000000000000000000000000"


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", KEY)
    monkeypatch.setattr(settings, "youtube_region", "IN")
    yt._cache.clear()


def vid(i, title, channel, views, secs, date="2024-01-01T00:00:00Z"):
    return {"id": f"v{i}", "title": title, "channel": channel, "views": views, "secs": secs, "date": date}


def api(videos, *, channels=None, seen=None, status=200, reason=None):
    by_id = {v["id"]: v for v in videos}

    async def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": {"code": status, "errors": [{"reason": reason}]}})
        p = request.url.params
        if request.url.path.endswith("/search") and p.get("type") == "channel":
            return httpx.Response(200, json={"items": [{"id": {"channelId": c["id"]}, "snippet": {"channelTitle": c["title"]}}
                                                       for c in channels or []]})
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"items": [{"id": {"videoId": v["id"]}, "snippet": {
                "title": v["title"], "channelTitle": v["channel"], "publishedAt": v["date"]}} for v in videos]})
        ids = p["id"].split(",")
        return httpx.Response(200, json={"items": [{"id": i, "statistics": {"viewCount": str(by_id[i]["views"])},
                                                    "contentDetails": {"duration": f"PT{by_id[i]['secs']}S"}} for i in ids]})
    return httpx.MockTransport(handler)


def search(q, videos, latest=False, **kw):
    return asyncio.run(yt.search(q, latest, transport=api(videos, **kw)))


KESARIYA = [
    vid(1, "Kesariya [Slowed + Reverb] Arijit Singh | Brahmastra", "Glim Lofi", 9_000_000, 260),
    vid(2, "Kesariya - Arijit Singh cover", "Riddhi studio", 200_000, 180),
    vid(3, "Kesariya - Brahmāstra | Ranbir Kapoor, Alia Bhatt | Pritam", "Sony Music India", 625_000_000, 173),
    vid(4, "kesariya #shorts", "someone", 5_000_000, 30),
]


def test_official_popular_upload_beats_edits_covers_and_shorts():
    f = search("kesariya song", KESARIYA)
    assert f.videos[0].videoId == "v3" and f.clear
    assert f.videos[0].url == "https://www.youtube.com/watch?v=v3"
    assert {v.videoId for v in f.videos[-2:]} <= {"v1", "v2", "v4"}


def test_edits_are_fine_when_asked_for():
    f = search("kesariya slowed reverb", KESARIYA)
    assert f.videos[0].videoId == "v1"


def test_request_sends_key_and_region_and_html_is_unescaped():
    seen = []
    f = search("tum hi ho", [vid(1, "&quot;Tum Hi Ho&quot; Aashiqui 2", "T-Series", 500_000_000, 268)], seen=seen)
    s = seen[0].url.params
    assert s["q"] == "tum hi ho" and s["regionCode"] == "IN" and s["type"] == "video" and s["key"] == KEY
    assert f.videos[0].title == '"Tum Hi Ho" Aashiqui 2' and f.videos[0].views == 500_000_000


def test_not_clear_when_no_title_has_the_words():
    f = search("study music", [vid(1, "Lofi beats to relax", "Chill", 1000, 3600), vid(2, "Deep focus", "X", 900, 3000)])
    assert not f.clear


def test_latest_uses_the_named_channel_newest_first_and_skips_shorts():
    seen = []
    videos = [vid(1, "Short clip", "MrBeast", 60_000_000, 64, "2026-11-24T00:00:00Z"),
              vid(2, "$250,000 Hunger Games", "MrBeast", 100_000_000, 2038, "2026-11-14T00:00:00Z"),
              vid(3, "Older video", "MrBeast", 200_000_000, 1200, "2026-10-31T00:00:00Z")]
    f = search("latest mrbeast video", videos, latest=True, channels=[{"id": "UCX", "title": "MrBeast"}], seen=seen)
    vs = [r for r in seen if r.url.path.endswith("/search") and r.url.params.get("type") == "video"][0].url.params
    assert vs["channelId"] == "UCX" and vs["order"] == "date"
    assert f.channel == "MrBeast" and f.videos[0].videoId == "v2" and f.clear


def test_results_are_cached():
    seen = []
    transport = api(KESARIYA, seen=seen)
    asyncio.run(yt.search("kesariya", False, transport=transport))
    asyncio.run(yt.search("Kesariya", False, transport=transport))
    assert len(seen) == 2          # one search + one details call, then the cache


@pytest.mark.parametrize("status,reason,expected", [(403, "quotaExceeded", "quota"), (400, "keyInvalid", "bad_key"),
                                                    (500, "backendError", "error")])
def test_errors_are_short_and_never_contain_the_key(status, reason, expected):
    with pytest.raises(yt.YouTubeError) as e:
        search("kesariya", [], status=status, reason=reason)
    assert e.value.reason == expected and KEY not in str(e.value)


def test_no_key_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(settings, "youtube_api_key", "")
    with pytest.raises(yt.YouTubeError) as e:
        search("kesariya", KESARIYA)
    assert e.value.reason == "not_configured"


def test_endpoint_returns_best_and_503_on_errors(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app

    async def fake(q, latest=False):
        return yt.Found(q, latest, [yt.Video("v3", "Kesariya", "Sony Music India", url="https://www.youtube.com/watch?v=v3")], True)
    monkeypatch.setattr(yt, "search", fake)
    c = TestClient(app)
    r = c.post("/ai/youtube/search", json={"query": "kesariya"})
    assert r.status_code == 200 and r.json()["best"]["videoId"] == "v3" and r.json()["clear"]

    async def broken(q, latest=False):
        raise yt.YouTubeError("quota", "quotaExceeded")
    monkeypatch.setattr(yt, "search", broken)
    r = c.post("/ai/youtube/search", json={"query": "kesariya"})
    assert r.status_code == 503 and r.json()["detail"] == "quota" and KEY not in json.dumps(r.json())
