"""Which HeyGen presenters look Indian.

HeyGen has no country or ethnicity field, and guessing from names went wrong (the picker showed "Anton" and
"Beckett" because they were cheap men). So each presenter's photo is shown to Claude once, a dozen at a time, and
the yes/no answer is kept on disk. One photo per person is enough: all looks of a person share HeyGen's group id
(older saved lists have no group id, then the first word of the name stands in).

Cost: a small photo is about 130 tokens, so checking 500 people once is well under US$0.25 of Claude credit.
New presenters are checked as HeyGen adds them.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx

from . import config, core, db, thumbs

log = logging.getLogger("agent.faces")

MODEL = "claude-sonnet-5-5"
BATCH = 12            # photos per Claude call
MAX_PER_RUN = 240     # people per background run; the rest are checked on the next run
PHOTO_SIDE = 384

PROMPT = (
    "These are stock presenter photos from HeyGen. Arambhika, an Indian B2B battery parts supplier, is casting a "
    "presenter for YouTube Shorts aimed at Indian buyers and wants someone Indian viewers see as one of their own. "
    "For each numbered photo, say whether the person appears to be of Indian / South Asian origin. Answer true only "
    "when that is clearly the case; answer false when unsure, when there is no person, or when the photo is unclear."
)
TOOL = {
    "name": "verdicts",
    "description": "One answer per numbered photo.",
    "input_schema": {
        "type": "object",
        "properties": {"items": {"type": "array", "items": {
            "type": "object",
            "properties": {"photo": {"type": "integer"}, "indian": {"type": "boolean"}},
            "required": ["photo", "indian"], "additionalProperties": False}}},
        "required": ["items"], "additionalProperties": False,
    },
}

_cache: dict[str, Any] = {}


def _file() -> Path:
    return config.DATA_DIR / "face_check.json"


def load() -> dict[str, dict]:
    """{person key: {"indian": bool, "look": look id, "at": time}} from disk, kept in memory."""
    f = _file()
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return {}
    if _cache.get("mtime") != mtime:
        try:
            _cache.update(data=json.loads(f.read_text()), mtime=mtime)
        except (OSError, ValueError):
            return _cache.get("data") or {}
    return _cache.get("data") or {}


def _save(data: dict[str, dict]) -> None:
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(f)
    _cache.clear()


def person(a: dict) -> str:
    """Key for the person in a look: HeyGen's group id, else the first word of the name."""
    if a.get("group"):
        return "g:" + a["group"]
    word = re.split(r"[\s_\-]+", (a.get("name") or a.get("id") or "").strip().lower())[0]
    return "n:" + (word or a.get("id", ""))


def verdict(a: dict) -> bool | None:
    """True / False once the photo was checked, None while not checked yet."""
    v = load().get(person(a))
    return None if v is None else bool(v.get("indian"))


def mark(a: dict, indian: bool) -> None:
    """Record an answer without asking Claude (e.g. a presenter we made ourselves)."""
    data = dict(load())
    data[person(a)] = {"indian": indian, "look": a.get("id", ""), "at": db.iso()}
    _save(data)


def pending(avatars: list[dict]) -> list[dict]:
    """One look per unchecked person (men and unknown gender only), cheapest first."""
    done = load()
    seen: set[str] = set()
    out = []
    for a in sorted(avatars, key=lambda x: (x.get("cost_rank", 0), -x.get("fit", 0), x.get("name", "").lower())):
        key = person(a)
        if key in seen or key in done or not a.get("image") or a.get("gender") == "female":
            continue
        seen.add(key)
        out.append(a)
    return out


async def _photo(client: httpx.AsyncClient, url: str) -> bytes | None:
    try:
        r = await client.get(url, follow_redirects=True)
        r.raise_for_status()
        return await asyncio.to_thread(thumbs.shrink, r.content, PHOTO_SIDE)
    except Exception as e:
        log.warning("presenter photo %s: %s", url[:80], e)
        return None


async def _ask(params: dict[str, Any]) -> Any:
    """One Claude call. Tests replace this."""
    return await core._client().messages.create(**params)


async def _check_batch(looks: list[dict], photos: list[bytes]) -> dict[int, bool]:
    content: list[dict] = [{"type": "text", "text": PROMPT}]
    for i, data in enumerate(photos, 1):
        content += [{"type": "text", "text": f"Photo {i}:"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                 "data": base64.b64encode(data).decode()}}]
    core.check_budget()
    resp = await _ask(dict(model=MODEL, max_tokens=2000, messages=[{"role": "user", "content": content}],
                           tools=[TOOL], tool_choice={"type": "tool", "name": "verdicts"}))
    core.record("presenter_check", MODEL, resp.usage)
    call = next((b for b in resp.content if getattr(b, "type", "") == "tool_use"), None)
    if call is None:
        raise RuntimeError("Claude gave no answer for the presenter photos")
    return {int(x["photo"]): bool(x["indian"]) for x in (call.input or {}).get("items", [])
            if isinstance(x, dict) and "photo" in x}


async def check(avatars: list[dict], limit: int = MAX_PER_RUN) -> int:
    """Check unchecked presenters' photos. Saves after every batch, so a stop keeps what was done.
    Returns how many people were checked."""
    todo = pending(avatars)[:limit]
    if not todo or not config.is_set("ANTHROPIC_API_KEY"):
        return 0
    done = 0
    async with httpx.AsyncClient(timeout=30) as client:
        for start in range(0, len(todo), BATCH):
            chunk = todo[start:start + BATCH]
            got = await asyncio.gather(*(_photo(client, a["image"]) for a in chunk))
            data = dict(load())
            ok = [(a, p) for a, p in zip(chunk, got) if p]
            for a, p in zip(chunk, got):
                if not p:   # no usable photo: leave it out of the picker
                    data[person(a)] = {"indian": False, "look": a["id"], "at": db.iso(), "note": "no photo"}
            if ok:
                answers = await _check_batch([a for a, _ in ok], [p for _, p in ok])
                for i, (a, _) in enumerate(ok, 1):
                    data[person(a)] = {"indian": answers.get(i, False), "look": a["id"], "at": db.iso()}
            _save(data)
            done += len(chunk)
    yes = sum(1 for v in load().values() if v.get("indian"))
    db.log("video", f"Checked {done} presenter photos for Indian looks; {yes} Indian-looking presenters so far")
    return done
