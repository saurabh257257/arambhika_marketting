"""YouTube Data API v3: upload, stats, comments (OAuth refresh token from the Keys page)."""
from __future__ import annotations

import json
import time
from pathlib import Path

import httpx

from . import config

API = "https://www.googleapis.com/youtube/v3"
_token: dict[str, float | str] = {"value": "", "expires": 0.0}


async def access_token() -> str:
    if _token["value"] and time.time() < float(_token["expires"]):
        return str(_token["value"])
    rt = config.get("YOUTUBE_REFRESH_TOKEN")
    if not rt:
        raise RuntimeError("YouTube is not connected (Keys page)")
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post("https://oauth2.googleapis.com/token", data={
            "grant_type": "refresh_token", "refresh_token": rt,
            "client_id": config.get("YOUTUBE_CLIENT_ID"), "client_secret": config.get("YOUTUBE_CLIENT_SECRET")})
    data = r.json()
    if "access_token" not in data:
        raise RuntimeError(f"YouTube sign-in failed: {data.get('error_description') or data.get('error')}")
    _token.update(value=data["access_token"], expires=time.time() + int(data.get("expires_in", 3600)) - 120)
    return data["access_token"]


async def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {await access_token()}"}


async def upload(path: Path, title: str, description: str, tags: list[str], privacy: str = "public") -> str:
    """Resumable upload. Returns the YouTube video ID."""
    meta = {
        "snippet": {"title": title[:100], "description": description[:4900], "tags": tags[:40], "categoryId": "28"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False},
    }
    size = path.stat().st_size
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=30)) as client:
        h = await _headers()
        r = await client.post(
            "https://www.googleapis.com/upload/youtube/v3/videos",
            params={"uploadType": "resumable", "part": "snippet,status"},
            headers={**h, "Content-Type": "application/json; charset=UTF-8",
                     "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
            content=json.dumps(meta))
        if r.status_code >= 400:
            raise RuntimeError(f"YouTube upload start failed: {r.text[:300]}")
        session_url = r.headers["Location"]
        with path.open("rb") as f:
            r = await client.put(session_url, content=f.read(),
                                 headers={**h, "Content-Type": "video/mp4"})
        if r.status_code >= 400:
            raise RuntimeError(f"YouTube upload failed: {r.text[:300]}")
        return r.json()["id"]


async def stats(video_ids: list[str]) -> dict[str, dict]:
    if not video_ids:
        return {}
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{API}/videos", params={"part": "statistics", "id": ",".join(video_ids[:50])},
                             headers=await _headers())
    data = r.json()
    if r.status_code >= 400:
        raise RuntimeError(data.get("error", {}).get("message", r.text[:200]))
    return {v["id"]: v.get("statistics", {}) for v in data.get("items", [])}


ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"


async def watch_time(video_ids: list[str], start: str, end: str) -> dict[str, dict]:
    """YouTube Analytics: average view seconds and percent watched per video, between two dates (YYYY-MM-DD).
    Needs the yt-analytics.readonly sign-in right (raises PermissionError without it)."""
    if not video_ids:
        return {}
    out: dict[str, dict] = {}
    async with httpx.AsyncClient(timeout=30) as client:
        for i in range(0, len(video_ids), 50):
            r = await client.get(ANALYTICS, params={
                "ids": "channel==MINE", "startDate": start, "endDate": end, "dimensions": "video",
                "metrics": "views,averageViewDuration,averageViewPercentage",
                "filters": "video==" + ",".join(video_ids[i:i + 50]), "maxResults": 50}, headers=await _headers())
            if r.status_code == 403:
                raise PermissionError("Reconnect YouTube once to allow watch time (Analytics)")
            data = r.json()
            if r.status_code >= 400:
                raise RuntimeError(data.get("error", {}).get("message", r.text[:200]))
            names = [h["name"] for h in data.get("columnHeaders", [])]
            for row in data.get("rows", []) or []:
                d = dict(zip(names, row))
                out[d["video"]] = {"avg_view_s": float(d.get("averageViewDuration") or 0),
                                   "avg_view_pct": float(d.get("averageViewPercentage") or 0)}
    return out


async def comments(video_id: str, limit: int = 20) -> list[dict]:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{API}/commentThreads", params={
            "part": "snippet", "videoId": video_id, "maxResults": limit, "order": "time"}, headers=await _headers())
    data = r.json()
    if r.status_code >= 400:
        raise RuntimeError(data.get("error", {}).get("message", r.text[:200]))
    out = []
    for t in data.get("items", []):
        top = t["snippet"]["topLevelComment"]
        s = top["snippet"]
        out.append({"id": top["id"], "author": s.get("authorDisplayName", ""), "text": s.get("textOriginal", ""),
                    "published": s.get("publishedAt", ""), "replies": t["snippet"].get("totalReplyCount", 0)})
    return out


async def reply(parent_id: str, text: str) -> None:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(f"{API}/comments", params={"part": "snippet"}, headers=await _headers(),
                              json={"snippet": {"parentId": parent_id, "textOriginal": text}})
    if r.status_code >= 400:
        raise RuntimeError(r.json().get("error", {}).get("message", r.text[:200]))


# ----- connect from the dashboard, check the connection, channel-wide comments -----

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly",
          "https://www.googleapis.com/auth/youtube.force-ssl",
          "https://www.googleapis.com/auth/yt-analytics.readonly"]   # watch time for the results report
# The OAuth client is a Desktop client, so Google only allows a localhost address to come back to. The page
# there does not load; the person copies that address from the browser bar and pastes it on the dashboard.
REDIRECT = "http://localhost"
_cache: dict[str, tuple[float, object]] = {}


def auth_url() -> str:
    from urllib.parse import urlencode
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": config.get("YOUTUBE_CLIENT_ID"), "redirect_uri": REDIRECT, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true"})


def code_from(pasted: str) -> str:
    """Accept the whole localhost address or just the code."""
    from urllib.parse import parse_qs, urlparse
    pasted = pasted.strip()
    if "code=" in pasted:
        q = parse_qs(urlparse(pasted).query) or parse_qs(pasted.split("?", 1)[-1])
        return (q.get("code") or [""])[0]
    return pasted


async def exchange_code(pasted: str) -> None:
    code = code_from(pasted)
    if not code:
        raise RuntimeError("No code found in what you pasted")
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post("https://oauth2.googleapis.com/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
            "client_id": config.get("YOUTUBE_CLIENT_ID"), "client_secret": config.get("YOUTUBE_CLIENT_SECRET")})
    data = r.json()
    if "refresh_token" not in data:
        raise RuntimeError(data.get("error_description") or data.get("error") or "Google gave no refresh token")
    config.set_values({"YOUTUBE_REFRESH_TOKEN": data["refresh_token"]})
    _token.update(value=data.get("access_token", ""), expires=time.time() + int(data.get("expires_in", 3600)) - 120)
    _cache.clear()


def forget_cache() -> None:
    _cache.clear()


async def _cached(key: str, seconds: int, make):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < seconds:
        return hit[1]
    value = await make()
    _cache[key] = (time.time(), value)
    return value


async def status(force: bool = False) -> dict:
    """Is YouTube connected, with which rights, and the channel's numbers. Cached 10 minutes."""
    if force:
        _cache.pop("status", None)

    async def make() -> dict:
        out: dict = {"ok": False, "problems": [], "scopes": [], "channel": {}}
        if not config.is_set("YOUTUBE_REFRESH_TOKEN"):
            out["problems"].append("YouTube is not connected yet.")
            return out
        try:
            tok = await access_token()
        except Exception as e:
            out["problems"].append(str(e))
            return out
        async with httpx.AsyncClient(timeout=20) as client:
            ti = await client.get("https://oauth2.googleapis.com/tokeninfo", params={"access_token": tok})
            ch = await client.get(f"{API}/channels", params={"part": "snippet,statistics", "mine": "true"},
                                  headers={"Authorization": f"Bearer {tok}"})
        scopes = (ti.json().get("scope") or "").split() if ti.status_code == 200 else []
        out["scopes"] = scopes
        has = lambda s: any(x.endswith(s) for x in scopes)  # noqa: E731
        out["can_upload"] = has("youtube.upload") or has("/auth/youtube")
        out["can_read"] = has("youtube.readonly") or has("youtube.force-ssl") or has("/auth/youtube")
        out["can_reply"] = has("youtube.force-ssl") or has("/auth/youtube")
        out["can_watch_time"] = has("yt-analytics.readonly")   # not a problem: only the watch-time column needs it
        if not out["can_upload"]:
            out["problems"].append("The YouTube sign-in can't upload videos.")
        if not out["can_read"]:
            out["problems"].append("The YouTube sign-in can't read views and comments.")
        if not out["can_reply"]:
            out["problems"].append("The YouTube sign-in can't post comment replies.")
        items = ch.json().get("items", []) if ch.status_code == 200 else []
        if items:
            it = items[0]
            st = it.get("statistics", {})
            out["channel"] = {"id": it["id"], "title": it["snippet"].get("title", ""),
                              "handle": it["snippet"].get("customUrl", ""),
                              "subscribers": st.get("subscriberCount", "0"), "views": st.get("viewCount", "0"),
                              "videos": st.get("videoCount", "0")}
        elif out["can_read"]:
            out["problems"].append("No YouTube channel found for this sign-in.")
        out["ok"] = not out["problems"]
        return out
    return await _cached("status", 600, make)


async def channel_comments(channel_id: str, limit: int = 30, force: bool = False) -> list[dict]:
    """Newest comments on any of the channel's videos, with whether the channel already replied."""
    if force:
        _cache.pop("comments", None)

    async def make() -> list[dict]:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"{API}/commentThreads", params={
                "part": "snippet,replies", "allThreadsRelatedToChannelId": channel_id, "maxResults": limit,
                "order": "time"}, headers=await _headers())
        data = r.json()
        if r.status_code >= 400:
            raise RuntimeError(data.get("error", {}).get("message", r.text[:200]))
        out = []
        for t in data.get("items", []):
            top = t["snippet"]["topLevelComment"]
            s = top["snippet"]
            if (s.get("authorChannelId") or {}).get("value") == channel_id:
                continue  # our own comment
            ours = [x["snippet"].get("textOriginal", "") for x in (t.get("replies") or {}).get("comments", [])
                    if (x["snippet"].get("authorChannelId") or {}).get("value") == channel_id]
            out.append({"id": top["id"], "video_id": t["snippet"].get("videoId", ""),
                        "author": s.get("authorDisplayName", ""), "text": s.get("textOriginal", ""),
                        "published": s.get("publishedAt", ""), "replies": t["snippet"].get("totalReplyCount", 0),
                        "our_reply": ours[-1] if ours else ""})
        return out
    return await _cached("comments", 300, make)
