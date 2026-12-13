"""Daily product Shorts: Claude script -> approval -> HeyGen render -> approval -> YouTube."""
from __future__ import annotations

import json
import logging
import random
from datetime import datetime, timedelta
from typing import Any

import anthropic
import httpx

from . import brain, config, db, youtube

log = logging.getLogger("agent.video")
HEYGEN = "https://api.heygen.com"

SCRIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "YouTube Shorts title, max 90 characters, ends with #Shorts"},
        "script": {"type": "string", "description": "What the presenter says, 70-110 words, about 40 seconds"},
        "description": {"type": "string", "description": "YouTube description, 2-4 lines, includes the product link"},
        "tags": {"type": "array", "items": {"type": "string"}, "description": "8-12 search tags"},
    },
    "required": ["title", "script", "description", "tags"],
    "additionalProperties": False,
}

SCRIPT_PROMPT = """You write short vertical videos (YouTube Shorts) for Arambhika, which sells lithium battery \
pack parts in India. A presenter avatar speaks the script to camera. Make one product the hero: what it is, \
who uses it, one or two concrete specs from the data, and a clear call to action (WhatsApp us or visit \
arambhika.com). Use only facts given below. No prices unless given; no claims about stock or delivery. \
Spoken style, short sentences, no emojis or hashtags inside the script. Language: {language}."""


def init() -> None:
    with db.connect() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS videos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day TEXT NOT NULL,
            product_id TEXT,
            product_name TEXT DEFAULT '',
            title TEXT DEFAULT '',
            script TEXT DEFAULT '',
            description TEXT DEFAULT '',
            tags TEXT DEFAULT '[]',
            status TEXT NOT NULL,   -- script_ready | rendering | ready | uploading | published | rejected | failed
            heygen_id TEXT DEFAULT '',
            video_url TEXT DEFAULT '',
            thumbnail_url TEXT DEFAULT '',
            youtube_id TEXT DEFAULT '',
            stats TEXT DEFAULT '{}',
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );""")


def get(vid: int):
    with db.connect() as c:
        return c.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone()


def update(vid: int, **fields: Any) -> None:
    fields["updated_at"] = db.iso()
    cols = ",".join(f"{k}=?" for k in fields)
    with db.connect() as c:
        c.execute(f"UPDATE videos SET {cols} WHERE id=?", (*fields.values(), vid))


def pick_product() -> dict | None:
    with db.connect() as c:
        recent = {r["product_id"] for r in c.execute(
            "SELECT product_id FROM videos WHERE created_at>=?", (db.iso(db.now() - timedelta(days=45)),))}
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM products WHERE (status='active' OR status='') AND name!=''")]
    fresh = [r for r in rows if r["id"] not in recent] or rows
    if not fresh:
        return None
    # Prefer products with a price and a description: they make better videos.
    fresh.sort(key=lambda r: (bool(r.get("min_rate")), len(r.get("description") or "")), reverse=True)
    return random.choice(fresh[: max(10, len(fresh) // 4)])


async def make_script(product_id: str | None = None) -> int:
    if product_id:
        with db.connect() as c:
            row = c.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
        product = dict(row) if row else None
    else:
        product = pick_product()
    if not product:
        raise RuntimeError("No products yet. Connect Zoho first.")
    s = db.all_settings()
    link = f"{s['store_product_url']}{product['url']}" if product.get("url") else "https://www.arambhika.com"
    facts = (f"Product: {product['name']}\nCategory: {product['category']}\nLink: {link}\n"
             + (f"List price: Rs {product['min_rate']:g}\n" if product.get("min_rate") else "")
             + f"Details: {product.get('description') or '(none)'}\n\n# Business knowledge\n{brain.knowledge_text()}")
    client = anthropic.AsyncAnthropic(api_key=config.get("ANTHROPIC_API_KEY") or None)
    params: dict[str, Any] = dict(
        model=s["reply_model"], max_tokens=4000,
        system=SCRIPT_PROMPT.format(language=s["video_language"]),
        messages=[{"role": "user", "content": facts}],
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCRIPT_SCHEMA}},
    )
    try:
        resp = await client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
    except anthropic.BadRequestError:
        resp = await client.messages.create(**params)
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined to write this script")
    data = json.loads(next(b.text for b in resp.content if b.type == "text"))
    today = datetime.now(config.TZ).date().isoformat()
    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO videos(day,product_id,product_name,title,script,description,tags,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (today, product["id"], product["name"], data["title"], data["script"], data["description"],
             json.dumps(data["tags"]), "script_ready", db.iso(), db.iso()))
        vid = cur.lastrowid
    db.log("video", f"Script ready: {data['title']}")
    if s["video_mode"] == "auto":
        await render(vid)
    else:
        db.notify("approval", f"Video script ready for approval: {data['title']}", f"/videos#v{vid}")
    return vid


def _heygen_headers() -> dict[str, str]:
    key = config.get("HEYGEN_API_KEY")
    if not key:
        raise RuntimeError("HeyGen API key not set (Keys page)")
    return {"x-api-key": key, "Content-Type": "application/json"}


async def render(vid: int) -> None:
    v = get(vid)
    s = db.all_settings()
    if not s["heygen_avatar_id"] or not s["heygen_voice_id"]:
        update(vid, status="failed", error="Choose a HeyGen avatar and voice on the Videos page")
        return
    body = {
        "title": v["title"][:100],
        "caption": True,
        "dimension": {"width": 1080, "height": 1920},
        "callback_id": f"arambhika-{vid}",
        "video_inputs": [{
            "character": {"type": "avatar", "avatar_id": s["heygen_avatar_id"], "avatar_style": "normal"},
            "voice": {"type": "text", "voice_id": s["heygen_voice_id"], "input_text": v["script"], "speed": 1.0},
            "background": {"type": "color", "value": s["video_background"]},
        }],
    }
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{HEYGEN}/v2/video/generate", json=body, headers=_heygen_headers())
    data = r.json()
    if r.status_code >= 400 or data.get("error"):
        err = data.get("error") or r.text[:300]
        update(vid, status="failed", error=f"HeyGen: {err}")
        db.notify("alert", f"HeyGen could not start the video: {err}", f"/videos#v{vid}")
        return
    update(vid, status="rendering", heygen_id=data["data"]["video_id"], error="")
    db.log("video", f"HeyGen rendering started for '{v['title']}'")


async def poll_rendering() -> None:
    with db.connect() as c:
        rows = c.execute("SELECT * FROM videos WHERE status='rendering'").fetchall()
    for v in rows:
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r = await client.get(f"{HEYGEN}/v1/video_status.get", params={"video_id": v["heygen_id"]},
                                     headers=_heygen_headers())
            d = r.json().get("data") or {}
        except Exception as e:
            log.warning("HeyGen status failed: %s", e)
            continue
        status = d.get("status")
        if status == "completed":
            url = d.get("video_url_caption") or d.get("video_url") or ""
            update(v["id"], status="ready", video_url=url, thumbnail_url=d.get("thumbnail_url") or "")
            db.log("video", f"Video ready: {v['title']}")
            if db.get_setting("video_mode") == "auto":
                await publish(v["id"])
            else:
                db.notify("approval", f"Video ready to watch and approve: {v['title']}", f"/videos#v{v['id']}")
        elif status == "failed":
            err = d.get("error")
            update(v["id"], status="failed", error=f"HeyGen: {json.dumps(err) if isinstance(err, dict) else err}")
            db.notify("alert", f"HeyGen video failed: {v['title']}", f"/videos#v{v['id']}")


async def refresh_video_url(vid: int) -> str:
    """HeyGen links expire after 7 days; ask again for a fresh one."""
    v = get(vid)
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{HEYGEN}/v1/video_status.get", params={"video_id": v["heygen_id"]}, headers=_heygen_headers())
    d = r.json().get("data") or {}
    url = d.get("video_url_caption") or d.get("video_url") or v["video_url"]
    update(vid, video_url=url)
    return url


async def publish(vid: int) -> None:
    v = get(vid)
    if v["status"] not in ("ready", "failed") or not v["heygen_id"]:
        return
    update(vid, status="uploading", error="")
    path = config.DATA_DIR / "videos" / f"{vid}.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        url = await refresh_video_url(vid)
        async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=30), follow_redirects=True) as client:
            async with client.stream("GET", url) as r:
                r.raise_for_status()
                with path.open("wb") as f:
                    async for chunk in r.aiter_bytes(1 << 20):
                        f.write(chunk)
        yt_id = await youtube.upload(path, v["title"], v["description"], json.loads(v["tags"] or "[]"),
                                     db.get_setting("youtube_privacy"))
    except Exception as e:
        update(vid, status="failed", error=f"Upload: {e}")
        db.notify("alert", f"YouTube upload failed: {e}", f"/videos#v{vid}")
        return
    finally:
        path.unlink(missing_ok=True)
    update(vid, status="published", youtube_id=yt_id)
    db.log("video", f"Published on YouTube: https://youtube.com/shorts/{yt_id}")
    db.notify("info", f"Posted on YouTube: {v['title']}", f"https://youtube.com/shorts/{yt_id}")


async def refresh_stats() -> None:
    with db.connect() as c:
        rows = c.execute("SELECT id, youtube_id FROM videos WHERE youtube_id!='' ORDER BY id DESC LIMIT 50").fetchall()
    found = await youtube.stats([r["youtube_id"] for r in rows])
    for r in rows:
        if r["youtube_id"] in found:
            update(r["id"], stats=json.dumps(found[r["youtube_id"]]))


async def heygen_choices() -> tuple[list[dict], list[dict]]:
    async with httpx.AsyncClient(timeout=30) as client:
        a = await client.get(f"{HEYGEN}/v2/avatars", headers=_heygen_headers())
        v = await client.get(f"{HEYGEN}/v2/voices", headers=_heygen_headers())
    avatars = (a.json().get("data") or {}).get("avatars", [])
    voices = (v.json().get("data") or {}).get("voices", [])
    avatars = [{"id": x.get("avatar_id"), "name": x.get("avatar_name"), "image": x.get("preview_image_url")} for x in avatars]
    voices = [{"id": x.get("voice_id"), "name": x.get("name"), "language": x.get("language"), "gender": x.get("gender"),
               "preview": x.get("preview_audio")} for x in voices]
    voices.sort(key=lambda x: (0 if (x["language"] or "").lower().startswith(("hindi", "english")) else 1, x["language"] or ""))
    return avatars, voices


async def daily_tick() -> None:
    """Called every minute: make today's script at the set time, check renders."""
    s = db.all_settings()
    if s["video_daily"] and not s["kill_switch"] and config.is_set("ANTHROPIC_API_KEY"):
        now = datetime.now(config.TZ)
        hh, mm = (int(x) for x in s["video_time"].split(":"))
        if (now.hour, now.minute) >= (hh, mm):
            with db.connect() as c:
                done = c.execute("SELECT 1 FROM videos WHERE day=?", (now.date().isoformat(),)).fetchone()
            if not done:
                try:
                    await make_script()
                except Exception as e:
                    db.log("error", f"Daily video script failed: {e}")
                    db.notify("alert", f"Today's video script failed: {e}", "/videos")
                    # Record a failed row so we do not retry every minute.
                    with db.connect() as c:
                        c.execute("INSERT INTO videos(day,status,error,created_at,updated_at) VALUES(?,?,?,?,?)",
                                  (now.date().isoformat(), "failed", str(e)[:500], db.iso(), db.iso()))
    if config.is_set("HEYGEN_API_KEY"):
        await poll_rendering()
