"""Video tab: Create (own name, price, script and pictures), Library (finished videos) and Schedule (YouTube, Instagram).

Create flow, all in the background after he presses Create:
  pictures (chosen Zoho products + his uploads) are saved on the server
  -> script: his own, or written by the agent when left empty (never over 30 seconds)
  -> if "presenter holds the product": HeyGen makes a look of the chosen presenter holding the product
     (falls back to the normal presenter if HeyGen can't)
  -> HeyGen video -> ad version with logo, name, price, pictures, facts and contact bar -> Library.
Nothing is posted from here: posting is set on the Schedule page.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import shutil
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from . import config, db, instagram, library, video

log = logging.getLogger("agent.studio")
MAX_IMAGES = 6          # pictures that take turns in the product card
HOLD_WAIT_SECONDS = 600  # how long to wait for HeyGen to make the "holding the product" look
HOLD_POLL_SECONDS = 10
PLATFORMS = ("youtube", "instagram")
INSTAGRAM_LATE = timedelta(hours=24)   # an Instagram post later than this is not sent (saved before it was connected)

SCHEMA = """
CREATE TABLE IF NOT EXISTS video_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    video_id INTEGER NOT NULL,
    platform TEXT NOT NULL,          -- youtube | instagram
    post_at TEXT NOT NULL,           -- UTC ISO time
    status TEXT NOT NULL,            -- scheduled | posting | posted | failed | cancelled
    result TEXT DEFAULT '',          -- YouTube id, Instagram link, or the error
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_video_posts ON video_posts(status, post_at);
"""


def init() -> None:
    with db.connect() as c:
        c.executescript(SCHEMA)
    if not db.get_setting("daily_scripts_off_done"):
        # Saurabh (16 Dec): no daily scripts waiting in the Library; videos are made from the Create page.
        # One time only; Presenter settings can turn daily scripts back on.
        db.set_setting("video_daily", False)
        db.set_setting("daily_scripts_off_done", True)
        with db.connect() as c:
            n = c.execute("UPDATE videos SET status='rejected', error='Daily script removed (Create page instead)' "
                          "WHERE status='script_ready'").rowcount
        db.log("video", f"Daily video scripts switched off and {n} waiting script(s) removed, as asked. "
                        "Make videos on Videos > Create.")


# ---------- Create ----------

def _as_jpeg(data: bytes, max_side: int = 1600) -> bytes:
    from PIL import Image
    im = Image.open(io.BytesIO(data))
    im.load()
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    im = im.convert("RGB")
    im.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def create(name: str, price: str, script: str, product_ids: list[str], uploads: list[bytes], hold: bool,
           avatar_id: str = "", title: str = "", description: str = "", hashtags: str = "") -> int:
    """Save the request and its uploaded pictures. The caller starts make(vid) in the background.
    Title, description or hashtags left empty are written by the agent in make()."""
    from . import ytmeta
    name = " ".join(name.split())[:120]
    title = " ".join(title.split())[:ytmeta.TITLE_MAX]
    tags = ytmeta.clean_tags(hashtags) if hashtags.strip() else []
    first = product_ids[0] if product_ids else ""
    today = datetime.now(config.TZ).date().isoformat()
    with db.connect() as c:
        vid = c.execute(
            "INSERT INTO videos(day,product_id,product_name,title,script,description,tags,status,source,price,images,"
            "hold,product_ids,avatar_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (today, first, name, title, script.strip(), description.strip()[:4500], json.dumps(tags),
             "making", "custom", " ".join(price.split())[:30], "[]", "yes" if hold else "",
             json.dumps(product_ids), avatar_id.strip(), db.iso(), db.iso())).lastrowid
    names = []
    d = video.images_dir(vid)
    d.mkdir(parents=True, exist_ok=True)
    for data in uploads[:MAX_IMAGES]:
        try:
            jpg = _as_jpeg(data)
        except Exception as e:
            log.warning("upload is not a picture: %s", e)
            continue
        n = f"up{len(names) + 1}.jpg"
        (d / n).write_bytes(jpg)
        names.append(n)
    video.update(vid, images=json.dumps(names))
    db.log("video", f"New video requested on Create: {name}")
    return vid


async def _product_pictures(product_ids: list[str], room: int) -> list[bytes]:
    """Pictures of the chosen products: the store picture, then pictures added in the Knowledge base."""
    out: list[bytes] = []
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        for pid in product_ids:
            with db.connect() as c:
                row = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
            if not row:
                continue
            url = library.zoho_image_url(row)
            if url and len(out) < room:
                try:
                    r = await client.get(url)
                    if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                        out.append(r.content)
                except httpx.HTTPError as e:
                    log.warning("product picture download failed: %s", e)
            for f in library.list_files(pid):
                if len(out) >= room:
                    break
                if f["mime"].startswith("image/") and library.file_path(f).exists():
                    out.append(library.file_path(f).read_bytes())
    return out[:room]


async def _write_script(v) -> dict:
    """He left the script empty: the agent writes a 30-second one for the product name and chosen products."""
    from . import brain, core, tools
    products = json.loads(v["product_ids"] or "[]")
    details = []
    with db.connect() as c:
        for pid in products[:4]:
            r = c.execute("SELECT name, category, description FROM products WHERE id=?", (pid,)).fetchone()
            if r:
                details.append(dict(r))
    system = [{"type": "text", "text": video.SCRIPT_PROMPT.format(language=db.get_setting("video_language"))},
              {"type": "text", "text": "# Business knowledge\n" + brain.knowledge_text()}]
    ask = (f"Write a Short about: {v['product_name']}. Product data: {json.dumps(details, ensure_ascii=False)}. "
           "Use product_id from the data or an empty string.")
    res = await core.run("video_script", system, [{"role": "user", "content": ask}], [tools.T_SCRIPT],
                         effort="low", max_turns=2)
    return await video.fit_30_seconds(dict(res.final), system, ask)


def _heygen_error(r: httpx.Response) -> str:
    return video._err_text(r)


async def holding_look(vid: int, base_look: str, pictures: list[bytes], name: str) -> str:
    """Ask HeyGen for a look of the chosen presenter holding the product (prompt avatar with the product pictures
    as reference). Waits until it is ready. Returns the new look id."""
    refs = [{"type": "base64", "media_type": "image/jpeg",
             "data": base64.b64encode(await asyncio.to_thread(_as_jpeg, p, 1024)).decode()} for p in pictures[:3]]
    body = {"type": "prompt", "name": f"Arambhika {vid} holding {name}"[:90], "avatar_id": base_look,
            "aspect_ratio": "9:16", "reference_images": refs,
            "prompt": ("The same Indian man as the reference avatar, same face, hair and clothes, a friendly sales "
                       f"person, holding the product from the reference pictures ({name[:80]}) in one hand at chest "
                       "height so it is clearly visible, facing the camera, upper body, plain soft light grey "
                       "background, natural light, realistic photo.")}
    headers = {**video._heygen_headers(), "Idempotency-Key": video.idempotency_key(vid, "hold", video.get(vid)["created_at"])}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{video.HEYGEN}/v3/avatars", json=body, headers=headers)
        if r.status_code >= 400:
            raise RuntimeError(f"HeyGen said {r.status_code}: {_heygen_error(r)}")
        item = (r.json().get("data") or {}).get("avatar_item") or {}
        look = item.get("id")
        if not look:
            raise RuntimeError("HeyGen did not return the new look")
        waited = 0
        while (item.get("status") or "completed") not in ("completed", "failed"):
            if waited >= HOLD_WAIT_SECONDS:
                raise RuntimeError("HeyGen took too long to make the presenter with the product")
            await asyncio.sleep(HOLD_POLL_SECONDS)
            waited += max(1, HOLD_POLL_SECONDS)
            rr = await client.get(f"{video.HEYGEN}/v3/avatars/looks/{look}", headers=video._heygen_headers())
            if rr.status_code < 400:
                item = rr.json().get("data") or item
        if item.get("status") == "failed":
            raise RuntimeError(item.get("error") or "HeyGen could not make the presenter with the product")
    return look


async def fill_details(vid: int, script: str) -> None:
    """YouTube title, description and hashtags he left empty on Create: the agent writes them now."""
    from . import ytmeta
    v = video.get(vid)
    tags = json.loads(v["tags"] or "[]")
    if (v["title"] or "").strip() and (v["description"] or "").strip() and tags:
        return
    meta = await ytmeta.write(v["product_name"], script, json.loads(v["product_ids"] or "[]"))
    video.update(vid, title=(v["title"] or "").strip() or meta["title"],
                 description=(v["description"] or "").strip() or meta["description"],
                 tags=json.dumps(tags or meta["tags"]))


async def make(vid: int) -> None:
    """Background: pictures -> script -> (holding look) -> HeyGen. poll_rendering and make_ad do the rest."""
    v = video.get(vid)
    try:
        names = json.loads(v["images"] or "[]")
        products = json.loads(v["product_ids"] or "[]")
        room = MAX_IMAGES - len(names)
        if products and room > 0 and not any(n.startswith("p") for n in names):
            d = video.images_dir(vid)
            d.mkdir(parents=True, exist_ok=True)
            got = []
            for data in await _product_pictures(products, room):
                try:
                    n = f"p{len(got) + 1}.jpg"
                    (d / n).write_bytes(await asyncio.to_thread(_as_jpeg, data))
                    got.append(n)
                except Exception as e:
                    log.warning("product picture unusable: %s", e)
            names = got + names   # product pictures first, then his own
            video.update(vid, images=json.dumps(names))
        if not names:
            db.log("video", f"'{v['product_name']}': no pictures found, the video shows the name only")
        script = (v["script"] or "").strip()
        note = ""
        if not script:
            data = await _write_script(v)
            script = data.get("script") or ""
            note = "Script written by the agent."
        elif video.word_count(script) > video.MAX_WORDS:
            before = video.word_count(script)
            script = video.shorten(script)
            note = f"Your script had {before} words, shortened to {video.word_count(script)} to stay under 30 seconds."
        if not script:
            raise RuntimeError("No script")
        video.update(vid, script=script, error=note)
        await fill_details(vid, script)
        await video.ensure_presenter()
        s = dict(db.all_settings())
        if v["avatar_id"]:   # presenter chosen on the Create page for this video
            s["heygen_avatar_id"] = v["avatar_id"]
        look = ""
        if v["hold_look"]:
            look = v["hold_look"]   # made on an earlier try
        elif v["hold"] and names:
            try:
                look = await holding_look(vid, s["heygen_avatar_id"], video.saved_images(vid), v["product_name"])
                video.update(vid, hold_look=look)
                db.log("video", f"HeyGen made the presenter holding {v['product_name']}")
            except Exception as e:
                note = (note + " " if note else "") + f"Presenter could not hold the product ({e}); product shown beside him."
                video.update(vid, error=note)
                db.log("error", f"Holding look for '{v['product_name']}' failed: {e}")
        if look:
            s["heygen_avatar_id"] = look
        s["video_ad_style"] = True   # soft background that matches the ad layout
        err = ""
        for res in video.RESOLUTIONS:
            err = await video._start_render(vid, video.get(vid), s, res)
            if not err:
                if note:
                    video.update(vid, error=note)
                return
            if err.startswith("STOP "):
                err = err[5:]
                break
            if not any(k in err.lower() for k in ("resolution", "1080", "plan", "upgrade")):
                break
        raise RuntimeError(f"HeyGen: {err}")
    except Exception as e:
        log.exception("create video failed")
        video.update(vid, status="failed", error=str(e)[:400])
        db.log("error", f"Could not make the video '{v['product_name']}': {e}")
        db.notify("alert", f"Could not make the video '{v['product_name']}': {e}", f"/videos/library#v{vid}")


def remove(vid: int) -> None:
    """Take a video out of the Library and free its files. Scheduled posts of it are cancelled."""
    video.update(vid, status="rejected")
    for p in (video.ad_path(vid), video.plain_path(vid)):
        p.unlink(missing_ok=True)
    shutil.rmtree(video.images_dir(vid), ignore_errors=True)
    with db.connect() as c:
        c.execute("UPDATE video_posts SET status='cancelled' WHERE video_id=? AND status='scheduled'", (vid,))


_picker_cache: dict[str, Any] = {}
PICKER_TTL = 60   # seconds; the Create page opens at once on repeat visits


def products_for_picker() -> list[dict]:
    hit = _picker_cache.get("data")
    if hit and time.monotonic() - _picker_cache["at"] < PICKER_TTL and _picker_cache.get("db") == str(config.DATA_DIR):
        return hit
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM products WHERE (status='active' OR status='') AND name!='' ORDER BY category, name")]
    extra = library.extras([r["id"] for r in rows])   # one query for all files, not one per product
    out = []
    for r in rows:
        pic = library.picture_url(r, extra.get(r["id"], {}).get("files"))
        out.append({"id": r["id"], "name": r["name"], "category": r["category"] or "", "pic": library.thumb_url(r["id"], pic),
                    "full": pic})
    _picker_cache.update(data=out, at=time.monotonic(), db=str(config.DATA_DIR))
    return out


def categories(products: list[dict]) -> list[str]:
    return sorted({p["category"] for p in products if p["category"]}, key=str.lower)


# ---------- Library ----------

KINDS = {"ai": "AI video", "nonai": "Non-AI video"}


def video_kind(v) -> str:
    """'nonai' for picture Shorts made on our server, 'ai' for HeyGen presenter videos (custom or daily)."""
    return "nonai" if (v["source"] or "") == "slides" else "ai"


def library_rows(kind: str = "") -> dict:
    with db.connect() as c:
        making = c.execute("SELECT * FROM videos WHERE status IN ('making','rendering','uploading') OR "
                           "(status='ready' AND ad_status='making') ORDER BY id DESC").fetchall()
        done = c.execute("SELECT * FROM videos WHERE (status='ready' AND COALESCE(ad_status,'')!='making') OR "
                         "status='published' OR (status='failed' AND (video_url!='' OR source IN ('custom','slides'))) "
                         "ORDER BY id DESC LIMIT 100").fetchall()
        posts = [dict(r) for r in c.execute("SELECT * FROM video_posts WHERE status!='cancelled' ORDER BY post_at")]
    by_video: dict[int, list] = {}
    for p in posts:
        by_video.setdefault(p["video_id"], []).append(p)
    counts = {"": len(done), "ai": 0, "nonai": 0}
    for v in done:
        counts[video_kind(v)] += 1
    if kind in KINDS:
        making = [v for v in making if video_kind(v) == kind]
        done = [v for v in done if video_kind(v) == kind]
    return {"making": making, "done": done, "posts": by_video, "counts": counts, "kind": kind if kind in KINDS else ""}


# ---------- Schedule ----------

def parse_local(when: str) -> datetime:
    """'2026-12-17T10:30' typed in India time -> aware datetime."""
    dt = datetime.fromisoformat(when.strip())
    return dt.replace(tzinfo=config.TZ) if dt.tzinfo is None else dt


def add_post(vid: int, platform: str, when: str) -> int:
    if platform not in PLATFORMS:
        raise ValueError("Unknown platform")
    v = video.get(vid)
    if not v or v["status"] not in ("ready", "published", "failed") or not (video.library_file(vid) or v["heygen_id"]):
        raise ValueError("Pick a finished video from the Library")
    at = parse_local(when)
    with db.connect() as c:
        pid = c.execute("INSERT INTO video_posts(video_id,platform,post_at,status,created_at) VALUES(?,?,?,?,?)",
                        (vid, platform, db.iso(at.astimezone(timezone.utc)), "scheduled", db.iso())).lastrowid
    db.log("video", f"Scheduled '{v['title']}' on {platform} for {at.astimezone(config.TZ):%d %b %H:%M} IST")
    return pid


def cancel_post(pid: int) -> None:
    with db.connect() as c:
        c.execute("UPDATE video_posts SET status='cancelled' WHERE id=? AND status IN ('scheduled','failed')", (pid,))


def posts(platform: str) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT p.*, v.title, v.product_name FROM video_posts p JOIN videos v ON v.id=p.video_id "
                         "WHERE p.platform=? AND p.status!='cancelled' ORDER BY p.status!='scheduled', p.post_at DESC "
                         "LIMIT 50", (platform,)).fetchall()
    return [dict(r) for r in rows]


def _set_post(pid: int, **fields: Any) -> None:
    cols = ",".join(f"{k}=?" for k in fields)
    with db.connect() as c:
        c.execute(f"UPDATE video_posts SET {cols} WHERE id=?", (*fields.values(), pid))


async def run_due() -> None:
    """Every minute: post the videos whose time has come, YouTube first, then Instagram."""
    if db.get_setting("kill_switch"):
        return
    await _due_youtube()
    await _due_instagram()


async def _due_youtube() -> None:
    with db.connect() as c:
        due = [dict(r) for r in c.execute("SELECT * FROM video_posts WHERE platform='youtube' AND status='scheduled' "
                                          "AND post_at<=? ORDER BY post_at", (db.iso(),))]
    for p in due:
        v = video.get(p["video_id"])
        if not v or v["status"] == "rejected":
            _set_post(p["id"], status="cancelled", result="Video removed")
            continue
        if not config.is_set("YOUTUBE_REFRESH_TOKEN"):
            _set_post(p["id"], status="failed", result="YouTube is not connected (Schedule page)")
            db.notify("alert", f"Could not post '{v['title']}': YouTube is not connected", "/videos/schedule")
            continue
        _set_post(p["id"], status="posting")
        try:
            yt = await video.upload_youtube(v["id"])
        except Exception as e:
            _set_post(p["id"], status="failed", result=str(e)[:300])
            db.log("error", f"Scheduled YouTube post of '{v['title']}' failed: {e}")
            db.notify("alert", f"Scheduled YouTube post failed: {v['title']}: {e}", "/videos/schedule")
            continue
        _set_post(p["id"], status="posted", result=yt)
        video.update(v["id"], status="published", youtube_id=yt)
        db.log("video", f"Posted on YouTube as scheduled: https://youtube.com/shorts/{yt}")
        db.notify("info", f"Posted on YouTube: {v['title']}", f"https://youtube.com/shorts/{yt}")
        mirror_to_instagram(v["id"])


def mirror_to_instagram(vid: int) -> bool:
    """A video that just went on YouTube also goes out as a Reel now. Instagram has no unlisted or private posts,
    so only when YouTube videos are public. Never a second time for the same video."""
    if not (db.get_setting("instagram_mirror") and instagram.connected()
            and db.get_setting("youtube_privacy") == "public"):
        return False
    with db.connect() as c:
        if c.execute("SELECT 1 FROM video_posts WHERE video_id=? AND platform='instagram' AND status!='cancelled'",
                     (vid,)).fetchone():
            return False
        c.execute("INSERT INTO video_posts(video_id,platform,post_at,status,created_at) VALUES(?,?,?,?,?)",
                  (vid, "instagram", db.iso(), "scheduled", db.iso()))
    return True


async def _due_instagram() -> None:
    """Posts wait while Instagram is not connected."""
    if not instagram.connected():
        return
    with db.connect() as c:
        due = [dict(r) for r in c.execute("SELECT * FROM video_posts WHERE platform='instagram' AND "
                                          "status='scheduled' AND post_at<=? ORDER BY post_at", (db.iso(),))]
    for p in due:
        v = video.get(p["video_id"])
        if not v or v["status"] == "rejected":
            _set_post(p["id"], status="cancelled", result="Video removed")
            continue
        if db.now() - datetime.fromisoformat(p["post_at"]) > INSTAGRAM_LATE:
            _set_post(p["id"], status="failed", result="Its time passed before it could be posted. Schedule it again.")
            continue
        _set_post(p["id"], status="posting")
        try:
            link = await video.upload_instagram(v["id"])
        except Exception as e:
            why = str(e) or type(e).__name__
            _set_post(p["id"], status="failed", result=why[:300])
            db.log("error", f"Instagram post of '{v['title']}' failed: {why}")
            db.notify("alert", f"Instagram post failed: {v['title']}: {why}", "/videos/schedule#instagram")
            continue
        _set_post(p["id"], status="posted", result=link)
        db.log("video", f"Posted on Instagram: {link}")
        db.notify("info", f"Posted on Instagram: {v['title']}",
                  link if link.startswith("https://") else "/videos/schedule#instagram")


def restart_cleanup() -> None:
    """Work cut short by a restart: tell him, so he can press Try again."""
    with db.connect() as c:
        c.execute("UPDATE videos SET status='failed', error='Stopped by a server restart. Press Try again.' "
                  "WHERE status='making' AND COALESCE(source,'')!='slides'")   # picture videos start again
        c.execute("UPDATE video_posts SET status='failed', result='Server restarted during the upload. Check ' || "
                  "CASE platform WHEN 'instagram' THEN 'Instagram' ELSE 'YouTube' END || "
                  "' before scheduling it again.' WHERE status='posting'")
