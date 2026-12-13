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
        "snippet": {"title": title[:100], "description": description[:4900], "tags": tags[:30], "categoryId": "28"},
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
