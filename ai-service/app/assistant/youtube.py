"""Finding the right YouTube video with the YouTube Data API v3, so the phone can open that exact video.

YouTube's own ranking often puts edits first (seen 2026-11-28: "kesariya song" -> slowed+reverb lofi, a fan cover, a
fan edit), and reading results off the phone screen is fragile. Here AURA asks the API for more results, looks at
each one's views and length, and ranks them for what was asked:

  * every word asked for in the title (or the channel name) counts most
  * official uploads (label channels, "- Topic" / VEVO channels, "official" in the title) and popular ones rise
  * slowed/reverb/lofi/8D/cover/remix/karaoke/reaction/status edits and Shorts sink, unless the user asked for them
  * "latest X": the channel named X, newest upload first

The key stays on the server (settings.youtube_api_key). Quota: a search costs 100 units of the 10,000 free daily
units (about 99 searches a day); results are cached, and quota/key problems come back as a clear error so the phone
falls back to searching inside the YouTube app."""
from __future__ import annotations

import html
import math
import re
import time
from dataclasses import asdict, dataclass

import httpx
import structlog

from app.core.config import settings

logger = structlog.get_logger()

API = "https://www.googleapis.com/youtube/v3"
CACHE_S = 6 * 3600
_cache: dict[tuple[str, bool], tuple[float, "Found"]] = {}


class YouTubeError(Exception):
    """Search couldn't run (no key, quota used up, network): the phone falls back to the app's own search."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass
class Video:
    videoId: str
    title: str
    channel: str
    publishedAt: str | None = None
    views: int | None = None
    durationS: int | None = None
    url: str = ""
    score: float = 0.0
    matchesAll: bool = False


@dataclass
class Found:
    query: str
    latest: bool
    videos: list[Video]
    clear: bool                    # the best one plainly is what was asked for: play it without asking
    channel: str | None = None     # "latest X": the channel the uploads came from

    def to_dict(self) -> dict:
        return {"query": self.query, "latest": self.latest, "clear": self.clear, "channel": self.channel,
                "best": asdict(self.videos[0]) if self.videos else None, "videos": [asdict(v) for v in self.videos]}


# words that describe the request, not the video's title
_FILLER = re.compile(r"\b(song|songs|video|videos|music|track|full|official|the|a|an|of|by|from|on|youtube|play|"
                     r"latest|newest|new|recent|last|uploads?|please|me)\b", re.I)
# edits and re-uploads: sink unless the request names them
_EDITS = {
    "slowed": r"slowed", "reverb": r"reverb", "lofi": r"lo-?fi", "8d": r"\b8d\b", "cover": r"\bcover\b",
    "remix": r"\bremix\b", "karaoke": r"karaoke", "instrumental": r"instrumental", "reaction": r"\breact(?:ion|ing)\b",
    "status": r"\bstatus\b", "shorts": r"#shorts?\b", "sped up": r"sped ?up", "nightcore": r"nightcore",
    "mashup": r"mash-?up", "ringtone": r"ringtone", "loop": r"\b(?:1|one|10) ?(?:hour|hr)\b|\bloop\b",
    "edit": r"\bedit\b", "ai": r"\bai (?:cover|version|song)\b",
}
_OFFICIAL_TITLE = re.compile(r"\bofficial\b|\(full (?:video|song)\)|full video|lyrical", re.I)
# well-known Indian and global label channels (a small boost; any channel can still win on the other signals)
_LABELS = re.compile(r"^(t-series|sony music india|zee music company|tips official|saregama music|yrf|"
                     r"speed records|times music|desi music factory|white hill music|aditya music|lahari music|"
                     r"think music india|sony music south|eros now music|universal music india|warner music india)$", re.I)


def _words(text: str) -> list[str]:
    t = _FILLER.sub(" ", (text or "").lower())
    return [w for w in re.findall(r"[\w']+", t) if len(w) > 1 or w.isdigit()]


def _norm(text: str) -> str:
    return " " + re.sub(r"[^\w]+", " ", (text or "").lower()) + " "


def _duration(iso: str | None) -> int | None:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def score(v: Video, query: str, position: int, latest: bool = False) -> float:
    want = _words(query)
    title, chan = _norm(v.title), _norm(v.channel)
    hits = sum(1 for w in want if f" {w} " in title or f" {w} " in chan)
    v.matchesAll = bool(want) and hits == len(want)
    s = 6.0 * (hits / len(want) if want else 0.5)
    asked = (query or "").lower()
    for name, rx in _EDITS.items():
        if re.search(rx, v.title, re.I) and not re.search(rx, asked, re.I):
            s -= 4.0
    if v.durationS is not None and v.durationS <= 75 and "short" not in asked:
        s -= 4.0                                   # a Short, not the video
    official = (_LABELS.match(v.channel.strip()) or v.channel.lower().endswith(" - topic")
                or v.channel.lower().endswith("vevo") or _OFFICIAL_TITLE.search(v.title))
    if official:
        s += 2.0
    if v.views:
        s += 0.6 * math.log10(v.views + 1)          # 1M views ~ +3.6, 1K ~ +1.8
    if latest:
        s += max(0.0, 3.0 - 0.3 * position)         # the API's newest-first order matters most
    else:
        s -= 0.15 * position                        # YouTube's own relevance, as a tie-breaker
    v.score = round(s, 2)
    return s


async def _get(client: httpx.AsyncClient, path: str, **params) -> dict:
    key = settings.youtube_api_key.strip()
    if not key:
        raise YouTubeError("not_configured", "YOUTUBE_API_KEY is not set")
    try:
        r = await client.get(f"{API}/{path}", params={**params, "key": key})
    except httpx.HTTPError as exc:
        raise YouTubeError("network", type(exc).__name__) from exc
    if r.status_code != 200:
        try:
            err = (r.json().get("error") or {})
            why = ((err.get("errors") or [{}])[0].get("reason")) or str(r.status_code)
        except ValueError:
            why = str(r.status_code)
        reason = "quota" if why in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded") else \
            "bad_key" if why in ("keyInvalid", "API_KEY_INVALID", "forbidden", "accessNotConfigured") or r.status_code in (400, 403) \
            else "error"
        raise YouTubeError(reason, why)           # never includes the key
    return r.json()


async def _channel_for(client: httpx.AsyncClient, query: str) -> tuple[str, str] | None:
    """The channel the user named ("latest MrBeast video" -> MrBeast), when one plainly matches."""
    want = _words(query)
    if not want:
        return None
    data = await _get(client, "search", part="snippet", type="channel", q=" ".join(want), maxResults=5,
                      regionCode=settings.youtube_region)
    compact = "".join(want)
    for it in data.get("items") or []:
        title = html.unescape((it.get("snippet") or {}).get("channelTitle") or "")
        if re.sub(r"[^\w]", "", title.lower()).startswith(compact) or all(f" {w} " in _norm(title) for w in want):
            cid = (it.get("id") or {}).get("channelId") or (it.get("snippet") or {}).get("channelId")
            if cid:
                return cid, title
    return None


async def search(query: str, latest: bool = False, *, transport: httpx.AsyncBaseTransport | None = None) -> Found:
    q = re.sub(r"\s+", " ", (query or "").strip())
    if not q:
        raise YouTubeError("empty_query")
    ck = (q.lower(), latest)
    hit = _cache.get(ck)
    if hit and time.time() - hit[0] < CACHE_S:
        return hit[1]
    async with httpx.AsyncClient(timeout=12, transport=transport) as client:
        channel = None
        params = dict(part="snippet", type="video", maxResults=15, regionCode=settings.youtube_region,
                      safeSearch="moderate")
        if latest:
            ch = await _channel_for(client, q)
            if ch:
                channel = ch[1]
                params.update(channelId=ch[0], order="date")
            else:
                params.update(q=" ".join(_words(q)) or q, order="date")
        else:
            params.update(q=q)
        data = await _get(client, "search", **params)
        items = [it for it in data.get("items") or [] if (it.get("id") or {}).get("videoId")]
        videos = []
        for it in items:
            sn = it.get("snippet") or {}
            vid = it["id"]["videoId"]
            videos.append(Video(videoId=vid, title=html.unescape(sn.get("title") or ""),
                                channel=html.unescape(sn.get("channelTitle") or ""), publishedAt=sn.get("publishedAt"),
                                url=f"https://www.youtube.com/watch?v={vid}"))
        if videos:   # views and length (1 unit for all of them)
            details = await _get(client, "videos", part="contentDetails,statistics",
                                 id=",".join(v.videoId for v in videos))
            by_id = {d.get("id"): d for d in details.get("items") or []}
            for v in videos:
                d = by_id.get(v.videoId) or {}
                views = (d.get("statistics") or {}).get("viewCount")
                v.views = int(views) if str(views or "").isdigit() else None
                v.durationS = _duration((d.get("contentDetails") or {}).get("duration"))
    for i, v in enumerate(videos):
        score(v, q if not channel else "", i, latest)
        if channel:
            v.matchesAll = True   # every upload is from the channel asked for
    # for "latest", the newest-first bonus in score() keeps upload order, while Shorts and unasked-for edits still sink
    ranked = sorted(videos, key=lambda v: -v.score)
    # play straight away only when the best one has every word asked for (or is the named channel's newest upload);
    # otherwise the phone reads out the top few and asks which one
    clear = bool(ranked) and ranked[0].matchesAll
    found = Found(q, latest, ranked[:8], clear, channel)
    _cache[ck] = (time.time(), found)
    logger.info("youtube_search", results=len(ranked), clear=clear, latest=latest)   # no query text, no key
    return found
