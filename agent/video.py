"""Daily product Shorts: Claude script -> approval -> HeyGen render -> approval -> YouTube."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from . import adstyle, brain, config, costs, db, faces, youtube

log = logging.getLogger("agent.video")
HEYGEN = "https://api.heygen.com"

SCRIPT_PROMPT = """You write 30-second vertical videos (YouTube Shorts, never longer than 30 seconds: 50-65 spoken words) for Arambhika, a Noida company that makes and \
supplies lithium-ion battery pack parts (nickel strip, cells, BMS, busbars, holders) for B2B buyers in India. A presenter \
avatar, an Indian male salesman, speaks the script to camera. Sound like a confident, friendly Indian sales person \
talking to a battery pack maker: crisp, practical, no hype. Structure: a hook in the first sentence (a problem or \
question the buyer has), then the hero product: what it is, who uses it, one or two concrete specs from the data, \
then one clear call to action (WhatsApp or call us, the number is on screen, or visit arambhika.com). Use only facts \
given below. Never say prices, rates, costs or discounts, even when the data has them; no claims about stock or delivery. \
The screen shows the product photo and 3-4 size or spec labels next to the presenter, so name the one or two key sizes \
clearly (for example the width). Spoken style, short sentences, numbers written the way they are said \
(say "zero point one five millimetre", not "0.15mm"), no emojis, hashtags, brackets or stage directions in the \
script. Language: {language}. Keep Hindi words in Latin letters so the voice can read them."""


AGENT_VIDEO_STEPS = """

How you work: check recent_videos (avoid repeating a product or angle; learn from views and likes), \
common_questions (what customers ask: answer one in the video when it fits), then get_product for the hero \
product's full details and link. If you notice a fact worth saving for future replies (from product data or \
chats, never a guess), use suggest_knowledge. Finish by calling video_script."""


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
        cols = {r["name"] for r in c.execute("PRAGMA table_info(videos)")}
        # ad version: '' | making | done | failed. Create page videos: source='custom', price he typed, own
        # pictures (file names under images_dir), hold = presenter holds the product, hold_look = that HeyGen look.
        for col in ("ad_status", "ad_error", "ad_facts", "source", "price", "images", "hold", "hold_look",
                    "product_ids", "avatar_id", "engine",
                    "slides", "music", "per", "progress",   # Non-AI picture videos (nonai.py), source='slides'
                    "lang", "voice",                          # their language (lang.py) and voice-over on/off
                    "opts"):                                   # JSON: auto video options (hook, target seconds)
            if col not in cols:
                c.execute(f"ALTER TABLE videos ADD COLUMN {col} TEXT DEFAULT ''")


MAX_SECONDS = 30          # Saurabh: no video longer than 30 seconds
WORDS_PER_SECOND = 2.3    # Indian English presenter pace, a little slower than reading
MAX_WORDS = int(MAX_SECONDS * WORDS_PER_SECOND) - 3   # 66 words, leaves room for pauses


def word_count(text: str) -> int:
    return len((text or "").split())


def est_seconds(text: str) -> int:
    return round(word_count(text) / WORDS_PER_SECOND)


def shorten(text: str, limit: int = MAX_WORDS) -> str:
    """Last resort: keep whole sentences up to the word limit, always keeping the last one (the call to action)."""
    sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", text.strip()) if x.strip()]
    if not sentences:
        return " ".join(text.split()[:limit])
    last = sentences[-1]
    out: list[str] = []
    for x in sentences[:-1]:
        if word_count(" ".join(out + [x, last])) > limit:
            break
        out.append(x)
    result = " ".join(out + [last])
    return result if word_count(result) <= limit else " ".join(result.split()[:limit])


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


async def fit_30_seconds(data: dict, system: list | None = None, ask: str = "") -> dict:
    """Saurabh's rule: no video longer than 30 seconds. Ask Claude for a shorter version, then cut if still long."""
    from . import core, tools
    if system is None:
        system = [{"type": "text", "text": SCRIPT_PROMPT.format(language=db.get_setting("video_language"))},
                  {"type": "text", "text": "# Business knowledge\n" + brain.knowledge_text()}]
    for _ in range(2):
        n = word_count(data.get("script", ""))
        if n <= MAX_WORDS:
            break
        res = await core.run("video_script", system, [{"role": "user", "content": (
            f"{ask}\n\nThis draft has {n} words, which runs over 30 seconds. Rewrite it to at most {MAX_WORDS - 5} "
            f"words, same product, facts and call to action. Draft:\n{json.dumps(data, ensure_ascii=False)}")}],
            [tools.T_SCRIPT], effort="low", max_turns=2)
        data = {**data, **{k: v for k, v in res.final.items() if v}}
    if word_count(data.get("script", "")) > MAX_WORDS:
        data["script"] = shorten(data["script"])
    return no_prices(data)


def no_prices(data: dict) -> dict:
    """Saurabh's rule: never prices or rates in a video, its title or description."""
    for k in ("script", "title", "description"):
        if data.get(k):
            data[k] = adstyle.strip_prices(data[k])
    if isinstance(data.get("tags"), list):
        data["tags"] = [t for t in data["tags"] if not adstyle.has_price(t)]
    return data


async def shorten_waiting(vid: int) -> str:
    """Shorten a saved script that is over 30 seconds. It waits for approval again. Returns a note."""
    v = get(vid)
    before = word_count(v["script"])
    data = {"product_id": v["product_id"] or "", "title": v["title"], "script": v["script"],
            "description": v["description"], "tags": json.loads(v["tags"] or "[]")}
    try:
        data = await fit_30_seconds(data, ask=f"Shorten this Short about {v['product_name']}.")
    except Exception as e:
        log.warning("Claude shorten failed: %s", e)
        data["script"] = shorten(v["script"])
    note = (f"Shortened from {before} to {word_count(data['script'])} words (about {est_seconds(data['script'])} "
            "seconds) to keep it under 30 seconds. Read it and approve again.")
    update(vid, script=data["script"], title=data.get("title") or v["title"], status="script_ready", error=note)
    db.log("video", f"'{v['title']}': {note}")
    db.notify("approval", f"Script shortened to under 30 seconds, check and approve: {v['title']}", f"/videos/library#v{vid}")
    return note


async def make_script(product_id: str | None = None) -> int:
    """The agent picks a product (or uses the one given), looks things up, and writes a Shorts script."""
    from . import core, tools
    if product_id:
        with db.connect() as c:
            row = c.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
        product = dict(row) if row else None
        ask = f"Write today's Short about product id {product_id}."
    else:
        product = pick_product()
        ask = (f"Write today's Short. Suggested product: id {product['id']} ({product['name']}). You may pick a "
               "better one if recent videos already covered it or customers keep asking about something else."
               if product else "")
    if not product:
        raise RuntimeError("No products yet. Connect Zoho first.")
    s = db.all_settings()
    system = [
        {"type": "text", "text": SCRIPT_PROMPT.format(language=s["video_language"]) + AGENT_VIDEO_STEPS},
        {"type": "text", "text": "# Business knowledge\n" + brain.knowledge_text(), "cache_control": {"type": "ephemeral"}},
    ]
    res = await core.run("video_script", system, [{"role": "user", "content": ask}], tools.VIDEO_TOOLS,
                         effort="medium", max_turns=10)
    data = await fit_30_seconds(res.final, system, ask)
    with db.connect() as c:
        row = c.execute("SELECT * FROM products WHERE id=?", (data.get("product_id") or product["id"],)).fetchone()
    if row:
        product = dict(row)
    today = datetime.now(config.TZ).date().isoformat()
    with db.connect() as c:
        cur = c.execute(
            "INSERT INTO videos(day,product_id,product_name,title,script,description,tags,status,source,product_ids,"
            "hold,images,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            # Same look as the Create page: product pictures, presenter holding the product, logo and contact.
            (today, product["id"], product["name"], data["title"], data["script"], data["description"],
             json.dumps(data["tags"]), "script_ready", "custom", json.dumps([product["id"]]), "yes", "[]",
             db.iso(), db.iso()))
        vid = cur.lastrowid
    db.log("video", f"Script ready: {data['title']}")
    if s["video_mode"] == "auto":
        from . import studio
        update(vid, status="making")
        await studio.make(vid)
    else:
        db.notify("approval", f"Video script ready for approval: {data['title']}", f"/videos/library#v{vid}")
    return vid


def _heygen_headers() -> dict[str, str]:
    key = config.get("HEYGEN_API_KEY")
    if not key:
        raise RuntimeError("HeyGen API key not set (Keys page)")
    return {"x-api-key": key, "Content-Type": "application/json"}


async def quota() -> dict:
    """What is left on the HeyGen account (v3 /users/me). Returns {"credits": number|None, "label": text}."""
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{HEYGEN}/v3/users/me", headers=_heygen_headers())
    if r.status_code >= 400:
        raise RuntimeError(f"HeyGen said {r.status_code}: {_err_text(r)}")
    d = r.json().get("data") or {}
    kind = d.get("billing_type") or ""
    if kind == "wallet" and d.get("wallet"):
        w = d["wallet"]
        bal = w.get("remaining_balance")
        if (w.get("currency") or "").lower() == "usd":
            return {"credits": bal, "label": f"${bal:,.2f} left" if bal is not None else "balance unknown"}
        return {"credits": bal, "label": f"{bal:,.1f} credits left" if bal is not None else "credits unknown"}
    if kind == "subscription" and d.get("subscription"):
        cr = d["subscription"].get("credits") or {}
        left = sum((cr.get(k) or {}).get("remaining") or 0 for k in ("premium_credits", "add_on_credits"))
        return {"credits": left, "label": f"{left:,} credits left ({d['subscription'].get('plan') or 'plan'})"}
    if kind == "usage_based" and d.get("usage_based"):
        u = d["usage_based"]
        if u.get("remaining_credits") is not None:
            return {"credits": u["remaining_credits"], "label": f"{u['remaining_credits']:,.1f} credits left"}
        return {"credits": None, "label": f"${u.get('spending_current_usd') or 0:,.2f} spent of "
                                          f"${u.get('spending_cap_usd') or 0:,.2f} cap"}
    return {"credits": None, "label": "balance not shown by HeyGen"}


def _err_text(r: httpx.Response) -> str:
    try:
        e = r.json().get("error")
    except ValueError:
        return r.text[:300]
    if isinstance(e, dict):
        return e.get("message") or e.get("code") or json.dumps(e)[:300]
    return str(e or r.text[:300])


async def ensure_presenter() -> str:
    """If no presenter or voice is saved, choose the best Indian male match and save it. Returns a note."""
    s = db.all_settings()
    if s["heygen_avatar_id"] and s["heygen_voice_id"]:
        return ""
    avatars, voices = await heygen_choices()
    note = []
    if not s["heygen_avatar_id"]:
        pool = shortlist(avatars, voices)[0] or avatars
        if not pool:
            raise RuntimeError("HeyGen returned no presenters")
        a = pool[0]
        db.set_setting("heygen_avatar_id", a["id"])
        note.append(f"presenter {a['name']}")
        if not s["heygen_voice_id"] and a["voice_id"] and _has(a["voice_name"], INDIAN_HINTS):
            db.set_setting("heygen_voice_id", a["voice_id"])
            note.append(f"voice {a['voice_name']}")
    if not db.get_setting("heygen_voice_id"):
        pool = shortlist(avatars, voices)[1] or [v for v in voices if v["gender"] == "male"] or voices
        if not pool:
            raise RuntimeError("HeyGen returned no voices")
        db.set_setting("heygen_voice_id", pool[0]["id"])
        note.append(f"voice {pool[0]['name']}")
    text = "No presenter was chosen, so I picked " + " and ".join(note) + ". Change it on Presenter & settings."
    db.log("video", text)
    db.notify("info", text, "/videos/setup")
    return text


RESOLUTIONS = ["1080p", "720p"]


async def render(vid: int) -> None:
    v = get(vid)
    if adstyle.has_price(v["script"]):
        update(vid, script=adstyle.strip_prices(v["script"]))
        v = get(vid)
    if word_count(v["script"]) > MAX_WORDS:
        await shorten_waiting(vid)
        return
    try:
        await ensure_presenter()
    except Exception as e:
        update(vid, status="failed", error=f"Choose a presenter and voice on Presenter & settings ({e})")
        return
    s = db.all_settings()
    err = ""
    for res in RESOLUTIONS:
        err = await _start_render(vid, v, s, res)
        if not err:
            return
        if err.startswith("STOP "):
            update(vid, status="script_ready", error=err[5:])
            db.notify("alert", "The chosen HeyGen presenter needs a costlier engine. Pick another presenter.", "/videos/setup")
            return
        if not any(k in err.lower() for k in ("resolution", "1080", "plan", "upgrade")):
            break
    update(vid, status="failed", error=f"HeyGen: {err}")
    db.log("error", f"HeyGen could not start '{v['title']}': {err}")
    db.notify("alert", f"HeyGen could not start the video: {err}", f"/videos/library#v{vid}")


# HeyGen engines, cheapest first. Rough API cost for a 30 second Short (Dec 2026, HeyGen does not publish one table).
# Order by HeyGen's API price for studio avatars (help.heygen.com "API pricing explained", Dec 2026, per minute):
# Avatar III $0.99, Avatar 6 Turbo 1080p $3.00, Avatar IV $4.83, Avatar 6 1080p $6.00, Avatar V $7.20.
ENGINE_ORDER = ["avatar_iii", "heygen-avatar-6-turbo", "avatar_iv", "heygen-avatar-6", "avatar_v"]
ENGINE_PER_MIN = {"avatar_iii": 0.99, "heygen-avatar-6-turbo": 3.00, "avatar_iv": 4.83, "heygen-avatar-6": 6.00,
                  "avatar_v": 7.20}
ENGINE_NAMES = {"avatar_iii": "Avatar III", "avatar_iv": "Avatar IV", "heygen-avatar-6-turbo": "Avatar 6 Turbo",
                "heygen-avatar-6": "Avatar 6", "avatar_v": "Avatar V"}
ENGINE_COST = {e: f"about ${p / 2:.2f}" for e, p in ENGINE_PER_MIN.items()}  # for a 30 second Short

async def look_engines(look_id: str) -> list[str]:
    """Engines HeyGen allows for this presenter look ([] if HeyGen does not say)."""
    look = next((a for a in (_choices_cache.get("data") or ([], []))[0] if a["id"] == look_id), None)
    if look is not None:
        return look.get("engines") or []
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"{HEYGEN}/v3/avatars/looks/{look_id}", headers=_heygen_headers())
    if r.status_code >= 400:
        return []
    return [str(e) for e in ((r.json().get("data") or {}).get("supported_api_engines") or [])]


def pick_engine(engines: list[str], wanted: str) -> tuple[str | None, str]:
    """Choose the engine for a look. Returns (engine or None for HeyGen's choice, problem text or '')."""
    if wanted == "auto":
        return next((e for e in ENGINE_ORDER if e in engines), None), ""
    if not engines or wanted in engines:
        return wanted, ""
    can = ", ".join(f"{ENGINE_NAMES.get(e, e)} ({ENGINE_COST.get(e, 'cost unknown')})"
                    for e in ENGINE_ORDER if e in engines) or "an engine HeyGen did not name"
    return None, (f"This presenter can't use {ENGINE_NAMES.get(wanted, wanted)}; it only works with {can} per Short. "
                  "Choose another presenter on Presenter & settings, or set the engine to "
                  "'Cheapest this presenter allows' there, then approve again.")


async def _start_render(vid: int, v, s: dict, resolution: str) -> str:
    """Ask HeyGen (v3 POST /videos) for the video. Returns an error text, or '' when it started."""
    body: dict[str, Any] = {
        "type": "avatar",
        "avatar_id": s["heygen_avatar_id"],
        "script": v["script"],
        "voice_id": s["heygen_voice_id"],
        "title": (v["title"] or "Arambhika Short")[:100],
        "aspect_ratio": "9:16",
        "resolution": resolution,
        "fit": "cover",
        "background": {"type": "color", "value": adstyle.PRESENTER_BG if s.get("video_ad_style") else s["video_background"]},
        "caption": {"style": "default"},
        "callback_id": f"arambhika-{vid}",
    }
    engine, problem = pick_engine(await look_engines(s["heygen_avatar_id"]), s.get("heygen_engine") or "avatar_iii")
    if problem:
        return "STOP " + problem
    if engine:
        body["engine"] = {"type": engine}
    headers = {**_heygen_headers(), "Idempotency-Key": idempotency_key(vid, resolution, v["updated_at"])}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{HEYGEN}/v3/videos", json=body, headers=headers)
    try:
        data = r.json().get("data") or {}
    except ValueError:
        data = {}
    if r.status_code >= 400 or not data.get("video_id"):
        return _err_text(r)
    update(vid, status="rendering", heygen_id=data["video_id"], error="", engine=engine or "")
    db.log("video", f"HeyGen started '{v['title']}' ({resolution}, {ENGINE_NAMES.get((body.get('engine') or {}).get('type', ''), 'HeyGen default engine')})")
    return ""


def idempotency_key(vid: int, resolution: str, stamp: str) -> str:
    """A key HeyGen accepts (1-255 chars of A-Z a-z 0-9 _ - : .). Changes when the script is saved again, so a
    retry after an edit makes a new video, while a double click does not make two."""
    raw = f"arambhika-{vid}-{resolution}-{stamp}"
    return re.sub(r"[^A-Za-z0-9_\-:.]", "", raw)[:200]


async def _video_info(heygen_id: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{HEYGEN}/v3/videos/{heygen_id}", headers=_heygen_headers())
    if r.status_code >= 400:
        raise RuntimeError(f"HeyGen said {r.status_code}: {_err_text(r)}")
    return r.json().get("data") or {}


async def poll_rendering() -> None:
    with db.connect() as c:
        rows = c.execute("SELECT * FROM videos WHERE status='rendering' AND heygen_id!=''").fetchall()
    for v in rows:
        try:
            d = await _video_info(v["heygen_id"])
        except Exception as e:
            log.warning("HeyGen status failed: %s", e)
            continue
        status = d.get("status")
        if status == "completed":
            url = d.get("captioned_video_url") or d.get("video_url") or ""
            ad = bool(db.get_setting("video_ad_style")) or (v["source"] or "") == "custom"
            update(v["id"], status="ready", video_url=url, thumbnail_url=d.get("thumbnail_url") or "",
                   ad_status="making" if ad else "")
            secs = d.get("duration")
            db.log("video", f"Video ready: {v['title']}" + (f" ({round(secs)} s)" if secs else ""))
            try:
                costs.add_heygen(v["heygen_id"], v["title"], float(secs or est_seconds(v["script"] or "")),
                                 v["engine"] or "avatar_iii")
            except Exception as e:
                log.warning("HeyGen cost not recorded: %s", e)
            if ad:
                start_ad(v["id"])   # adds logo, product, facts and contact; then asks for approval
            else:
                await _video_done(v["id"])
        elif status == "failed":
            err = d.get("failure_message") or d.get("failure_code") or "unknown reason"
            update(v["id"], status="failed", error=f"HeyGen: {err}")
            db.log("error", f"HeyGen video failed: {v['title']}: {err}")
            db.notify("alert", f"HeyGen video failed: {v['title']}", f"/videos/library#v{v['id']}")


async def _video_done(vid: int) -> None:
    v = get(vid)
    if (v["source"] or "") == "custom":   # Create page: goes to the Library, posting is set on Schedule
        if not ad_path(vid).exists():
            try:
                await keep_plain(vid)
            except Exception as e:
                log.warning("could not keep plain video %s: %s", vid, e)
        db.log("video", f"Video ready in the Library: {v['title']}")
        db.notify("info", f"Video ready in the Library: {v['title']}", f"/videos/library#v{vid}")
        return
    if db.get_setting("video_mode") == "auto":
        await publish(vid)
    else:
        db.notify("approval", f"Video ready to watch and approve: {v['title']}", f"/videos/library#v{vid}")


# ---------- ad version: logo, product photo, fact tiles and contact bar around the presenter ----------

FACTS_PROMPT = """You plan the on-screen labels of a 30-second vertical product ad for Arambhika (lithium-ion battery \
pack parts, B2B, India). The screen shows the product photo big at the top, the presenter below on the left, and 3 or \
4 small label tiles on the right that appear one by one while the presenter speaks.

Pick 3 or 4 facts a buyer cares about, taken only from the product data or the script: sizes (width, thickness, \
length), material, cell type or series, current, use or application. Rules:
- Never prices, rates, costs, discounts, stock or delivery promises.
- label: 1 or 2 words, e.g. Width, Thickness, Material, Use.
- value: at most 20 characters, digits and units as written, e.g. "8 mm", "0.15 mm", "Pure nickel", "E-bike packs".
- say: 2 to 4 words copied exactly from the script, at the moment this fact should appear (in the order spoken).
- measure: "horizontal" or "vertical" only for at most one size fact that matches the whole product as it appears \
in the photo along that direction (e.g. the width of a board seen from the top). If the photo shows a roll, a stack, \
an angle view, or you are unsure, use "none".
Finish by calling ad_facts."""

FACTS_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["facts"],
    "properties": {"facts": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["label", "value", "say", "measure"],
        "properties": {"label": {"type": "string"}, "value": {"type": "string"}, "say": {"type": "string"},
                       "measure": {"type": "string", "enum": ["horizontal", "vertical", "none"]}}}}},
}

_ad_tasks: set = set()


def ad_path(vid: int) -> Path:
    return config.DATA_DIR / "videos" / f"ad-{vid}.mp4"


def start_ad(vid: int) -> None:
    """Make the ad version in the background (2 to 4 minutes on the small server)."""
    import asyncio
    update(vid, ad_status="making", ad_error="")
    t = asyncio.create_task(make_ad(vid))
    _ad_tasks.add(t)
    t.add_done_callback(_ad_tasks.discard)


async def product_photo(product: dict | None) -> bytes | None:
    """A picture of the product: first one added in the Knowledge base, else the store picture."""
    from . import library
    if not product:
        return None
    for f in library.list_files(product["id"]):
        if f["mime"].startswith("image/") and library.file_path(f).exists():
            return library.file_path(f).read_bytes()
    url = library.zoho_image_url(product)
    if url:
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                r = await client.get(url)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                return r.content
        except httpx.HTTPError as e:
            log.warning("product photo download failed: %s", e)
    return None


async def plan_facts(v, product: dict | None, photo: bytes | None) -> list[dict]:
    """Claude picks 3-4 facts and when they appear. A small call (about 1 to 2 US cents)."""
    import base64
    from . import core, library
    from .core import Tool
    p = product or {}
    data = {"name": p.get("name") or v["product_name"], "category": p.get("category") or "",
            "description": adstyle.strip_prices(p.get("description") or ""),
            "notes": adstyle.strip_prices(library.get_notes(p["id"]) if p.get("id") else "")}
    content: list[dict] = []
    if photo:
        try:
            img = adstyle.trim_photo(photo)
            img.thumbnail((800, 800))
            buf = __import__("io").BytesIO()
            img.save(buf, "JPEG", quality=85)
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                        "data": base64.b64encode(buf.getvalue()).decode()}})
        except Exception as e:
            log.warning("photo for Claude failed: %s", e)
    content.append({"type": "text", "text": (
        ("The product photo as it will appear is attached.\n\n" if photo else "There is no product photo.\n\n")
        + f"Product data:\n{json.dumps(data, ensure_ascii=False)}\n\nScript:\n{adstyle.strip_prices(v['script'])}")})
    tool = Tool("ad_facts", "Finish: the 3 or 4 on-screen facts.", FACTS_SCHEMA, final=True)
    res = await core.run("video_ad_facts", [{"type": "text", "text": FACTS_PROMPT}],
                         [{"role": "user", "content": content}], [tool], effort="low", max_turns=2)
    return list(res.final.get("facts") or [])


async def make_ad(vid: int) -> None:
    """Build the ad version. If anything fails the plain HeyGen video stays, and Saurabh gets an alert."""
    v = get(vid)
    work = config.DATA_DIR / "videos" / f"work-{vid}"
    raw = config.DATA_DIR / "videos" / f"raw-{vid}.mp4"
    out = ad_path(vid)
    raw.parent.mkdir(parents=True, exist_ok=True)
    note = ""
    try:
        d = await _video_info(v["heygen_id"])
        url = d.get("video_url") or d.get("captioned_video_url")   # without HeyGen's captions: we draw our own
        if not url:
            raise RuntimeError("HeyGen gave no video link")
        async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=30), follow_redirects=True) as client:
            async with client.stream("GET", url) as r:
                r.raise_for_status()
                with raw.open("wb") as f:
                    async for chunk in r.aiter_bytes(1 << 20):
                        f.write(chunk)
            srt = ""
            if d.get("subtitle_url"):
                try:
                    rs = await client.get(d["subtitle_url"])
                    srt = rs.text if rs.status_code == 200 else ""
                except httpx.HTTPError:
                    srt = ""
        duration = await adstyle.probe_duration(raw)
        with db.connect() as c:
            row = c.execute("SELECT * FROM products WHERE id=?", (v["product_id"] or "",)).fetchone()
        product = dict(row) if row else None
        custom = (v["source"] or "") == "custom"
        photos = saved_images(vid) if custom else []
        photo = photos[0] if photos else (None if custom else await product_photo(product))
        try:
            raw_facts = await plan_facts(v, product, photo)
        except Exception as e:
            log.warning("fact planning failed: %s", e)
            raw_facts, note = [], f" (no fact tiles: {e})"
        cues = adstyle.parse_srt(srt)
        script = v["script"] if custom else adstyle.strip_prices(v["script"])
        facts = adstyle.schedule(adstyle.clean_facts(raw_facts), adstyle.word_times(cues, script, duration), duration)
        s = db.all_settings()
        name = (v["product_name"] if custom else "") or (product or {}).get("name") or v["product_name"] or v["title"]
        plan = adstyle.Plan(product_name=name, category=(product or {}).get("category") or "", photo=photo, facts=facts,
                            captions=adstyle.caption_chunks(cues, script, duration), duration=duration,
                            phone=s.get("ad_phone") or "93155 45821", website=s.get("ad_website") or "www.arambhika.com",
                            price=(v["price"] or "") if custom else "", photos=photos,
                            presenter_crop=adstyle.HOLD_CROP if (v["hold_look"] or "") else ())
        await adstyle.render(plan, raw, work, out)
        update(vid, ad_status="done", ad_error="", ad_facts=json.dumps(
            [{"label": f.label, "value": f.value, "at": round(f.at, 1)} for f in facts], ensure_ascii=False))
        db.log("video", f"Ad version ready for '{v['title']}': logo, product photo, {len(facts)} fact tiles, contact bar" + note)
    except Exception as e:
        log.exception("ad version failed")
        out.unlink(missing_ok=True)
        update(vid, ad_status="failed", ad_error=str(e)[:400])
        db.log("error", f"Could not make the ad version of '{v['title']}': {e}")
        db.notify("alert", f"Could not add logo, product and contact to '{v['title']}'. The plain video is kept: {e}",
                  f"/videos/library#v{vid}")
    finally:
        raw.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
    await _video_done(vid)


def images_dir(vid: int) -> Path:
    return config.DATA_DIR / "videos" / f"img-{vid}"


def saved_images(vid: int) -> list[bytes]:
    """Pictures chosen on the Create page (product pictures and his own uploads), in order."""
    v = get(vid)
    out = []
    for name in json.loads((v["images"] if v else "") or "[]"):
        p = images_dir(vid) / name
        if p.exists():
            out.append(p.read_bytes())
    return out


def plain_path(vid: int) -> Path:
    return config.DATA_DIR / "videos" / f"{vid}.mp4"


def library_file(vid: int) -> Path | None:
    """The finished video kept on the server: the ad version, else the plain HeyGen video."""
    for p in (ad_path(vid), plain_path(vid)):
        if p.exists() and p.stat().st_size > 0:
            return p
    return None


async def keep_plain(vid: int) -> Path:
    """Download HeyGen's captioned video and keep it (HeyGen links expire)."""
    path = plain_path(vid)
    path.parent.mkdir(parents=True, exist_ok=True)
    url = await refresh_video_url(vid)
    tmp = path.with_suffix(".part")
    async with httpx.AsyncClient(timeout=httpx.Timeout(300, connect=30), follow_redirects=True) as client:
        async with client.stream("GET", url) as r:
            r.raise_for_status()
            with tmp.open("wb") as f:
                async for chunk in r.aiter_bytes(1 << 20):
                    f.write(chunk)
    tmp.replace(path)
    return path


async def refresh_video_url(vid: int) -> str:
    """HeyGen download links expire; ask again for a fresh one."""
    v = get(vid)
    d = await _video_info(v["heygen_id"])
    url = d.get("captioned_video_url") or d.get("video_url") or v["video_url"]
    update(vid, video_url=url)
    return url


async def publish(vid: int, plain: bool = False) -> None:
    """Post on YouTube: the ad version when there is one (unless plain), else HeyGen's captioned video."""
    v = get(vid)
    if v["status"] not in ("ready", "failed") or not (v["heygen_id"] or library_file(vid)):
        return
    update(vid, status="uploading", error="")
    try:
        yt_id = await upload_youtube(vid, plain)
    except Exception as e:
        update(vid, status="failed", error=f"Upload: {e}")
        db.notify("alert", f"YouTube upload failed: {e}", f"/videos/library#v{vid}")
        return
    update(vid, status="published", youtube_id=yt_id)
    db.log("video", f"Published on YouTube: https://youtube.com/shorts/{yt_id}")
    db.notify("info", f"Posted on YouTube: {v['title']}", f"https://youtube.com/shorts/{yt_id}")


async def post_file(vid: int, plain: bool = False) -> Path:
    """The file to post: the ad version when it is done (unless plain), else the plain video."""
    ad = ad_path(vid)
    if not plain and (get(vid)["ad_status"] or "") == "done" and ad.exists():
        return ad
    return plain_path(vid) if plain_path(vid).exists() else await keep_plain(vid)


async def upload_instagram(vid: int) -> str:
    """Post the same file as a Reel. Returns the link to it."""
    from . import instagram, ytmeta
    v = get(vid)
    tags = ytmeta.clean_tags(json.loads(v["tags"] or "[]"))
    return await instagram.post_reel(await post_file(vid), instagram.caption(
        v["title"] or v["product_name"] or "", v["description"], tags))


async def upload_youtube(vid: int, plain: bool = False) -> str:
    """Upload the Library copy (ad version when there is one) to YouTube. The file stays in the Library."""
    v = get(vid)
    path = await post_file(vid, plain)
    from . import ytmeta
    tags = ytmeta.clean_tags(json.loads(v["tags"] or "[]"))
    return await youtube.upload(path, ytmeta.final_title(v["title"], v["product_name"] or ""),
                                ytmeta.final_description(v["description"], tags), ytmeta.api_tags(tags),
                                db.get_setting("youtube_privacy"))


async def refresh_stats() -> None:
    with db.connect() as c:
        rows = c.execute("SELECT id, youtube_id FROM videos WHERE youtube_id!='' ORDER BY id DESC LIMIT 50").fetchall()
    found = await youtube.stats([r["youtube_id"] for r in rows])
    for r in rows:
        if r["youtube_id"] in found:
            update(r["id"], stats=json.dumps(found[r["youtube_id"]]))


# Words that hint an avatar or voice fits "Indian male B2B salesman". HeyGen has no country field, so the
# shortlist is a best guess from names; the full list stays one tap away on the page.
INDIAN_HINTS = (
    "india", "indian", "hindi", "desi", "hinglish", "en-in", "hi-in",
    "aarav", "aditya", "ajay", "akash", "amit", "anand", "anil", "ankit", "arjun", "arun", "ashok", "deepak",
    "dev", "gaurav", "harsh", "kabir", "karan", "kunal", "madhur", "manish", "manoj", "mohit", "nikhil",
    "nitin", "prabhat", "pradeep", "pranav", "prakash", "rahul", "raj", "rajesh", "rakesh", "ravi", "rehaan",
    "rohan", "rohit", "sachin", "sanjay", "saurabh", "shiv", "siddharth", "sunil", "suresh", "tarun", "varun",
    "vijay", "vikram", "vikas", "vivek", "yash",
)
BUSINESS_HINTS = ("suit", "business", "office", "professional", "formal", "blazer", "executive", "sales",
                  "presenter", "corporate", "shirt", "tie", "meeting", "desk", "studio")

_choices_cache: dict[str, Any] = {}


def _has(text: str, words: tuple[str, ...]) -> bool:
    t = (text or "").lower()
    return any(re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", t) for w in words)


def _avatar_fit(a: dict) -> int:
    """Higher is a better match for an Indian male business presenter."""
    text = " ".join([a["name"] or "", " ".join(a["tags"])])
    score = 0
    if a["gender"] == "male":
        score += 2
    if _has(text, INDIAN_HINTS):
        score += 3
    if _has(text, BUSINESS_HINTS):
        score += 1
    return score


def _voice_fit(v: dict) -> int:
    text = f"{v['name']} {v['language']}"
    score = 0
    if v["gender"] == "male":
        score += 2
    lang = (v["language"] or "").lower()
    if "english" in lang or "hindi" in lang:
        score += 1
    if _has(text, INDIAN_HINTS):
        score += 3
    return score


async def _pages(client: httpx.AsyncClient, path: str, params: dict, max_pages: int) -> list[dict]:
    out: list[dict] = []
    token = None
    for _ in range(max_pages):
        q = dict(params, **({"token": token} if token else {}))
        r = await client.get(f"{HEYGEN}{path}", params=q, headers=_heygen_headers())
        if r.status_code >= 400:
            raise RuntimeError(f"HeyGen said {r.status_code} for {path}: {_err_text(r)}")
        body = r.json()
        out += body.get("data") or []
        token = body.get("next_token")
        if not body.get("has_more") or not token:
            break
    return out


def _gender(x: Any) -> str:
    g = str(x or "").lower()
    return "male" if g in ("male", "man", "m") else "female" if g in ("female", "woman", "f") else g


async def heygen_choices(force: bool = False) -> tuple[list[dict], list[dict]]:
    """Presenter looks and voices from HeyGen (v3), best matches for an Indian male salesman first.

    Cached for an hour because the lists are large and rarely change.
    """
    cached = _choices_cache.get("data")
    if cached and not force and (db.now() - _choices_cache["at"]).total_seconds() < 6 * 3600:
        return cached
    async with httpx.AsyncClient(timeout=30) as client:
        raw_looks = await _pages(client, "/v3/avatars/looks", {"limit": 50}, 100)
        raw_voices: list[dict] = []
        own_voices: set[str] = set()
        for params, pages in (({"type": "private", "limit": 100}, 3),
                              ({"type": "public", "language": "en", "locale": "en-IN", "gender": "male", "limit": 50}, 4),
                              ({"type": "public", "language": "hi", "gender": "male", "limit": 50}, 4),
                              ({"type": "public", "language": "en", "gender": "male", "limit": 50}, 6)):
            try:
                got = await _pages(client, "/v3/models/audio/voices", params, pages)
                if params["type"] == "private":
                    own_voices.update(str(x.get("voice_id")) for x in got)
                raw_voices += got
            except RuntimeError as e:
                log.warning("HeyGen voices %s: %s", params, e)
    seen: set[str] = set()
    voices = []
    for x in raw_voices:
        vid = x.get("voice_id")
        if not vid or vid in seen or (x.get("status") and x["status"] != "ACTIVE"):
            continue
        seen.add(vid)
        lang = " ".join(filter(None, [x.get("language") or "", x.get("locale") or ""]))
        voices.append({"id": vid, "name": x.get("name") or vid, "language": lang, "gender": _gender(x.get("gender")),
                       "preview": x.get("preview_audio_url") or "", "tags": [str(t) for t in (x.get("tags") or [])],
                       "own": vid in own_voices})
    voice_names = {x["id"]: x["name"] for x in voices}
    avatars = []
    for x in raw_looks:
        if not x.get("id") or (x.get("status") and str(x["status"]).lower() not in ("completed", "active", "ready")):
            continue
        engines = [str(e) for e in (x.get("supported_api_engines") or [])]
        av = {"id": x["id"], "name": x.get("name") or x["id"], "gender": _gender(x.get("gender")),
              "group": x.get("group_id") or "", "own": x.get("avatar_type") in ("photo_avatar", "digital_twin")
              or bool(x.get("status")),
              "image": x.get("preview_image_url") or "", "video": x.get("preview_video_url") or "",
              "premium": bool(engines) and "avatar_iii" not in engines and "avatar_iv" not in engines,
              "best_engine": next((e for e in ENGINE_ORDER if e in engines), ""),
              "engine_note": ", ".join(ENGINE_NAMES.get(e, e) for e in ENGINE_ORDER if e in engines),
              "tags": [str(t) for t in (x.get("tags") or [])] + ([x["avatar_type"]] if x.get("avatar_type") else []),
              "voice_id": x.get("default_voice_id") or "", "engines": engines,
              "portrait": x.get("preferred_orientation") == "portrait"}
        av["voice_name"] = voice_names.get(av["voice_id"], "")
        avatars.append(av)
    known = [ENGINE_ORDER.index(a["best_engine"]) for a in avatars if a["best_engine"]]
    lowest = min(known) if known else 0
    for av in avatars:
        rank = ENGINE_ORDER.index(av["best_engine"]) if av["best_engine"] else lowest
        av["cost_rank"] = rank
        av["cheap"] = rank == lowest   # cheapest engine any presenter on this account can use
        av["cost"] = ENGINE_COST.get(av["best_engine"] or ENGINE_ORDER[lowest], "")
        av["fit"] = _avatar_fit(av) + (1 if av["portrait"] else 0)
        # An Indian-sounding male matching voice is a strong hint the avatar is Indian too.
        if av["voice_name"] and _has(av["voice_name"], INDIAN_HINTS):
            av["fit"] += 3
        av["suggested"] = av["gender"] == "male" and av["fit"] >= 5 and av["cheap"]
    for vo in voices:
        vo["fit"] = _voice_fit(vo) + (3 if "en-in" in vo["language"].lower() or "hi" in vo["language"].lower().split() else 0)
        vo["suggested"] = vo["gender"] == "male" and vo["fit"] >= 5
    avatars.sort(key=lambda x: (x["cost_rank"], -x["fit"], x["name"].lower()))
    voices.sort(key=lambda x: (-x["fit"], x["language"].lower(), x["name"].lower()))
    _choices_cache.update(data=(avatars, voices), at=db.now())
    _save_choices(avatars, voices)
    return avatars, voices


def _choices_file() -> Path:
    return config.DATA_DIR / "heygen_choices.json"


def _save_choices(avatars: list[dict], voices: list[dict]) -> None:
    """Keep the lists on disk so they show at once after a restart (every update restarts the agent)."""
    try:
        f = _choices_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"at": db.iso(), "avatars": avatars, "voices": voices}, ensure_ascii=False))
        tmp.replace(f)
    except OSError as e:
        log.warning("could not save HeyGen lists: %s", e)


def load_saved_choices() -> bool:
    """Fill the in-memory cache from disk at start. Returns True when there was a saved copy."""
    try:
        data = json.loads(_choices_file().read_text())
        _choices_cache.update(data=(data["avatars"], data["voices"]), at=datetime.fromisoformat(data["at"]))
        return True
    except (OSError, ValueError, KeyError):
        return False


def choices_age() -> float | None:
    """Seconds since the cached HeyGen lists were loaded, or None when there are none."""
    if not _choices_cache.get("data"):
        return None
    return (db.now() - _choices_cache["at"]).total_seconds()


PICK_MAX = 10


PER_PERSON = 2   # looks of one person in the picker, so ten cards are not one man in ten jackets


def _name_hint(a: dict) -> bool:
    return _has(" ".join([a["name"], " ".join(a.get("tags") or []), a.get("voice_name") or ""]), INDIAN_HINTS)


def _indian(a: dict) -> bool:
    """Indian-looking: Claude's answer on the photo once checked (faces.py), until then the name."""
    v = faces.verdict(a)
    return _name_hint(a) if v is None else v


def _hinglish_voice(v: dict) -> bool:
    lang = (v.get("language") or "").lower()
    return "hi" in lang.split() or "hindi" in lang or "en-in" in lang or _has(
        f"{v['name']} {' '.join(v.get('tags') or [])}", INDIAN_HINTS)


def shortlist(avatars: list[dict], voices: list[dict], avatar_id: str = "", voice_id: str = "") -> tuple[list, list]:
    """Saurabh's picker: at most 10 Indian-looking presenters, cheapest first (each card shows its cost), and at
    most 10 voices that suit Hindi + English. Indian-looking comes from Claude checking each photo (faces.py);
    until a photo is checked, an Indian name counts and the card says 'check photo'. Non-Indian presenters are
    never used to fill the list. The current choice is always shown first."""
    ranked = sorted(avatars, key=lambda x: (not x.get("own"), x.get("cost_rank", 0), x["gender"] != "male", -x["fit"],
                                            x["name"].lower()))
    picked: list[dict] = []
    per: dict[str, int] = {}
    for a in ranked:
        if a["gender"] == "female" or not (a.get("own") or _indian(a)):
            continue
        key = faces.person(a)
        if per.get(key, 0) >= PER_PERSON:
            continue
        per[key] = per.get(key, 0) + 1
        picked.append(dict(a, guess=not a.get("own") and faces.verdict(a) is None))
        if len(picked) >= PICK_MAX:
            break
    vo = [v for v in voices if v.get("own") or _hinglish_voice(v)]
    vo.sort(key=lambda v: (not v.get("own"), v["gender"] != "male", -v["fit"]))
    vo = vo[:PICK_MAX]
    for lst, all_, cur in ((picked, avatars, avatar_id), (vo, voices, voice_id)):
        if cur and not any(x["id"] == cur for x in lst):
            now = next((x for x in all_ if x["id"] == cur), None)
            if now:
                lst.insert(0, dict(now, guess=False, current=True))
    return picked, vo


# Our own presenter: HeyGen makes a new person from a description (type "prompt") or from a photo of someone who
# agreed (type "photo"). HeyGen API price, Dec 2026: US$1.32 once to make a photo avatar; it then talks with
# Avatar III at US$0.99 a minute (about US$0.50 per 30 second Short) where HeyGen allows it.
NEW_PRESENTER_PROMPT = (
    "A friendly Indian man in his early thirties, a confident B2B sales person, short neat black hair, clean "
    "shaven or short trimmed beard, light blue formal shirt, standing facing the camera, upper body, plain soft "
    "light grey background, natural light, realistic photo.")
NEW_PRESENTER_WAIT = 270   # the background job stops at 300 s; a slower one still shows up later
NEW_PRESENTER_POLL = 10


# Our own voice: HeyGen "instant" clone from one recording (about a minute of clear speech is best; HeyGen uses at
# most the first 3 minutes). No fee to make it (Dec 2026 API price list); its speech is part of each video's cost.
NEW_VOICE_SECONDS = 120   # we send at most 2 minutes, as 24 kHz mono WAV (~6 MB, under HeyGen's 16 MB base64 cap)
NEW_VOICE_WAIT = 120


async def _voice_wav(audio: bytes) -> bytes:
    """Any phone or computer recording (m4a, mp3, ogg, webm, wav, even a video) -> WAV HeyGen accepts."""
    import tempfile
    exe = adstyle.ffmpeg_exe()
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "voice_in"   # a file, not a pipe: phone m4a files keep their index at the end
        src.write_bytes(audio)
        proc = await asyncio.create_subprocess_exec(
            exe, "-hide_banner", "-loglevel", "error", "-i", str(src), "-vn", "-t", str(NEW_VOICE_SECONDS),
            "-ac", "1", "-ar", "24000", "-f", "wav", "pipe:1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await proc.communicate()
    if proc.returncode != 0 or len(out) < 24000 * 2 * 5:   # under ~5 seconds of sound
        raise RuntimeError("Could not read that voice recording (or it is shorter than 5 seconds): "
                           + err.decode("utf-8", "replace")[-200:])
    return out


async def make_voice(audio: bytes, name: str = "Arambhika voice") -> dict:
    """Clone our own voice on HeyGen from one recording, wait until it is ready, choose it and return it."""
    wav = await _voice_wav(audio)
    body = {"mode": "instant", "name": name[:90], "remove_background_noise": True,
            "audio": [{"type": "base64", "media_type": "audio/wav", "data": base64.b64encode(wav).decode()}]}
    async with httpx.AsyncClient(timeout=90) as client:
        r = await client.post(f"{HEYGEN}/v3/models/audio/voices", json=body, headers=_heygen_headers())
        if r.status_code >= 400:
            raise RuntimeError(f"HeyGen said {r.status_code} to the voice: {_err_text(r)}")
        item = r.json().get("data") or {}
        vid = item.get("voice_id")
        if not vid:
            raise RuntimeError("HeyGen did not return the new voice")
        waited = 0
        while str(item.get("status") or "ACTIVE").upper() not in ("ACTIVE", "FAILED"):
            if waited >= NEW_VOICE_WAIT:
                raise RuntimeError("HeyGen is still making the voice; it shows in the list once ready")
            await asyncio.sleep(NEW_PRESENTER_POLL)
            waited += max(1, NEW_PRESENTER_POLL)
            rr = await client.get(f"{HEYGEN}/v3/models/audio/voices/{vid}", headers=_heygen_headers())
            if rr.status_code < 400:
                item = rr.json().get("data") or item
    if str(item.get("status") or "").upper() == "FAILED":
        err = item.get("error") or {}
        raise RuntimeError("HeyGen could not make the voice: "
                           + ((err.get("message") if isinstance(err, dict) else str(err)) or "no reason given"))
    db.set_setting("heygen_voice_id", vid)
    text = f"Our own voice '{item.get('name') or name}' is ready and chosen for new videos."
    db.log("video", text)
    db.notify("info", text, "/videos/setup")
    return {"id": vid, "name": item.get("name") or name}


async def make_presenter(description: str = "", photo: bytes | None = None, name: str = "Arambhika presenter",
                         voice: bytes | None = None) -> dict:
    """Ask HeyGen for our own Indian presenter (and our own voice when a recording is given), wait until it is
    ready, choose it and return the new look."""
    if voice:
        await make_voice(voice)
        if not photo and not description:
            await heygen_choices(force=True)
            return {}
    if photo:
        from .studio import _as_jpeg
        jpg = await asyncio.to_thread(_as_jpeg, photo, 1600)
        body: dict[str, Any] = {"type": "photo", "name": name[:90],
                                "file": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.b64encode(jpg).decode()}}
    else:
        body = {"type": "prompt", "name": name[:90], "aspect_ratio": "9:16",
                "prompt": (description.strip() or NEW_PRESENTER_PROMPT)[:1000]}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{HEYGEN}/v3/avatars", json=body, headers=_heygen_headers())
        if r.status_code >= 400:
            raise RuntimeError(f"HeyGen said {r.status_code}: {_err_text(r)}")
        item = (r.json().get("data") or {}).get("avatar_item") or {}
        look = item.get("id")
        if not look:
            raise RuntimeError("HeyGen did not return the new presenter")
        waited = 0
        while (item.get("status") or "completed") not in ("completed", "failed", "pending_consent"):
            if waited >= NEW_PRESENTER_WAIT:
                raise RuntimeError("HeyGen is still making the presenter; it shows in the list once ready")
            await asyncio.sleep(NEW_PRESENTER_POLL)
            waited += max(1, NEW_PRESENTER_POLL)
            rr = await client.get(f"{HEYGEN}/v3/avatars/looks/{look}", headers=_heygen_headers())
            if rr.status_code < 400:
                item = rr.json().get("data") or item
    if item.get("status") == "pending_consent":
        raise RuntimeError("HeyGen wants consent from the person before this presenter can talk; open HeyGen > Avatars "
                           "to finish it, then it shows in the list")
    if item.get("status") == "failed":
        err = item.get("error") or {}
        raise RuntimeError((err.get("message") if isinstance(err, dict) else str(err)) or "HeyGen could not make the presenter")
    new = {"id": look, "name": item.get("name") or name, "group": item.get("group_id") or ""}
    faces.mark(new, True)
    db.set_setting("heygen_avatar_id", look)
    engines = ", ".join(ENGINE_NAMES.get(e, e) for e in ENGINE_ORDER if e in (item.get("supported_api_engines") or []))
    text = f"New presenter '{new['name']}' is ready and chosen for new videos" + (f" (works with {engines})." if engines else ".")
    db.log("video", text)
    db.notify("info", text, "/videos/setup")
    await heygen_choices(force=True)
    return new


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
                    db.notify("alert", f"Today's video script failed: {e}", "/youtube")
                    # Record a failed row so we do not retry every minute.
                    with db.connect() as c:
                        c.execute("INSERT INTO videos(day,status,error,created_at,updated_at) VALUES(?,?,?,?,?)",
                                  (now.date().isoformat(), "failed", str(e)[:500], db.iso(), db.iso()))
    if config.is_set("HEYGEN_API_KEY"):
        await poll_rendering()
