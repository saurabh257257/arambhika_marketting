"""Instagram Reels through Meta's Instagram API with Unified Login (graph.facebook.com, no Facebook Page needed).

The token comes from the Keys page: Meta app "Arambhika Chat Agent" > Use cases > Instagram API > API setup with
Unified login > Generate access tokens. The video file is sent straight from this server (resumable upload), so
it never needs a public link.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import httpx

from . import config

VERSION = "v27.0"
API = f"https://graph.facebook.com/{VERSION}"
UPLOAD = f"https://rupload.facebook.com/ig-api-upload/{VERSION}"
CAPTION_MAX = 2200
HASHTAGS = 5               # a few exact ones; the long YouTube list looks like spam on Instagram
COVER_MS = 1500            # the cover is this moment of the video: picture and all text are in, before the first change
UPLOAD_TRIES = 3           # Instagram can refuse a good file and take the same one minutes later (31 Dec 2026)
RETRY_SECONDS = 20
POLL_SECONDS = 60          # Meta asks for one check a minute, for at most 5 minutes
POLL_TIMES = 5
_cache: dict[str, tuple[float, dict]] = {}


def connected() -> bool:
    return config.is_set("INSTAGRAM_ACCESS_TOKEN")


def _headers(kind: str = "Bearer") -> dict[str, str]:
    token = config.get("INSTAGRAM_ACCESS_TOKEN")
    if not token:
        raise RuntimeError("Instagram is not connected (Keys page)")
    return {"Authorization": f"{kind} {token}"}


def _data(r: httpx.Response) -> dict:
    try:
        data = r.json()
    except ValueError:
        data = {}
    err = data.get("error") if isinstance(data, dict) else None
    if r.status_code >= 400 or err:
        err = err if isinstance(err, dict) else {}
        if err.get("code") == 190:
            raise RuntimeError("Instagram sign-in stopped working. Paste a new Instagram token on the Keys page.")
        raise RuntimeError(err.get("error_user_msg") or err.get("message") or f"Instagram error {r.status_code}")
    return data


def _upload_problem(r: httpx.Response) -> str:
    """Why Instagram refused the video file ("" when it took it). This server answers in its own shape:
    {"debug_info": {"type", "message"}}, where message can be JSON again."""
    try:
        data = r.json()
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    if r.status_code < 400 and data.get("success"):
        return ""
    info = data.get("debug_info") or data.get("error") or data
    why = (info.get("message") or info.get("type") or "") if isinstance(info, dict) else str(info)
    try:
        inner = json.loads(why)
        why = (inner.get("error") or {}).get("message") or why
    except (ValueError, AttributeError):
        pass
    return f"Instagram did not accept the video file: {why or 'no reason given'} (code {r.status_code})"[:300]


def forget_cache() -> None:
    _cache.clear()


async def account(force: bool = False) -> dict:
    """{'id', 'username'} of the Instagram account this token can post to. Cached 10 minutes."""
    hit = _cache.get("account")
    if hit and not force and time.time() - hit[0] < 600:
        return hit[1]
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{API}/me/assigned_instagram_accounts", params={"fields": "id,username"},
                             headers=_headers())
    found = _data(r).get("data") or []
    if not found:
        raise RuntimeError("This token has no Instagram account. Make it again with the Arambhika account chosen.")
    if len(found) > 1:
        names = ", ".join("@" + str(a.get("username", "?")) for a in found)
        raise RuntimeError(f"This token covers several Instagram accounts ({names}). Make one for Arambhika only.")
    _cache["account"] = (time.time(), found[0])
    return found[0]


def caption(title: str, description: str, tags: list[str]) -> str:
    """Title, description and a few hashtags, within Instagram's limit. #Shorts is a YouTube word, so it goes."""
    strip = lambda s: re.sub(r"[ \t]{2,}", " ", re.sub(r"(?<!\S)#\w+", "", s or "")).strip()  # noqa: E731
    head, body = strip(title), strip(description)
    if head and body.startswith(head):
        head = ""
    line = " ".join(f"#{t}" for t in [t for t in tags if t.lower() != "shorts"][:HASHTAGS])
    text = "\n\n".join(x for x in (head, body) if x)
    return "\n\n".join(x for x in (text[:CAPTION_MAX - len(line) - 2].rstrip(), line) if x)


async def post_reel(path: Path, text: str) -> str:
    """Upload and publish one Reel. Returns its link (or its media ID when Instagram gives no link)."""
    acc = await account()
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=30)) as client:
        for left in range(UPLOAD_TRIES - 1, -1, -1):   # nothing is public yet, so a new try can not post twice
            r = await client.post(f"{API}/{acc['id']}/media", headers=_headers(), data={
                "media_type": "REELS", "upload_type": "resumable", "caption": text, "share_to_feed": "true",
                "thumb_offset": str(COVER_MS)})   # without it Instagram uses the very first frame
            box = _data(r)["id"]
            r = await client.post(f"{UPLOAD}/{box}", content=path.read_bytes(), headers={
                **_headers("OAuth"), "offset": "0", "file_size": str(path.stat().st_size)})
            problem = _upload_problem(r)
            if not problem:
                break
            if not left:
                raise RuntimeError(problem)
            await asyncio.sleep(RETRY_SECONDS)
        for _ in range(POLL_TIMES):
            await asyncio.sleep(POLL_SECONDS)
            r = await client.get(f"{API}/{box}", params={"fields": "status_code,status"}, headers=_headers())
            st = _data(r)
            if st.get("status_code") == "FINISHED":
                break
            if st.get("status_code") in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram could not process the video: {st.get('status') or st['status_code']}")
        else:
            raise RuntimeError("Instagram took too long to process the video. Nothing was posted; schedule it again.")
        r = await client.post(f"{API}/{acc['id']}/media_publish", headers=_headers(), data={"creation_id": box})
        media = _data(r)["id"]
        try:   # it is posted now: a missing link must not look like a failed post
            r = await client.get(f"{API}/{media}", params={"fields": "permalink"}, headers=_headers())
            return _data(r).get("permalink") or media
        except (RuntimeError, httpx.HTTPError):
            return media
