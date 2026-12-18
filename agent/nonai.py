"""Videos > Non-AI Video: a Short made only from pictures (Zoho product pictures and his own uploads), 3 detail
lines per picture, the brand strips and a built-in music track. Drawn on the server by slideshow.py with
Pillow and ffmpeg: no Claude, no HeyGen, no cost.

One video is made at a time, in its own low-priority process, so the dashboard stays quick on the 1 CPU server.
The finished video goes to the Library (as the ad version) and is scheduled or posted like any other video.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path

import httpx

from . import config, db, library, slideshow, video

log = logging.getLogger("agent.nonai")

SOURCE = "slides"
MAX_PICTURES = slideshow.MAX_PICTURES
PER_CHOICES = (3, 4, 5, 6)          # seconds each picture is on screen
DEFAULT_PER = 4
LINE_MAX = 60                       # characters in one detail line
RENDER_TIMEOUT = 900                # seconds; a 30 second video takes 1 to 3 minutes on the server

MUSIC_DIR = Path(__file__).parent / "static" / "music"
# Our own tracks, made by tools/make_music.py from synthesised notes (no samples, no licence needed).
TRACKS = [
    ("1-bright-business", "Bright business", "Cheerful and confident, light drums (112 BPM)"),
    ("2-calm-factory", "Calm factory", "Soft and calm, no drums (72 BPM)"),
    ("3-tech-pulse", "Tech pulse", "Energetic electronic, strong beat (124 BPM)"),
    ("4-warm-acoustic", "Warm acoustic", "Friendly guitar strums (96 BPM)"),
    ("5-rising-story", "Rising story", "Starts soft and builds up (100 BPM)"),
]
MUSIC_EXT = (".m4a", ".mp3", ".aac", ".wav", ".ogg")
MUSIC_MAX_BYTES = 15 * 1024 * 1024

_lock = asyncio.Lock()   # one render at a time


def own_music_dir() -> Path:
    return config.DATA_DIR / "music"


def own_track(key: str) -> Path | None:
    for ext in MUSIC_EXT:
        p = own_music_dir() / f"{key}{ext}"
        if p.exists() and p.stat().st_size > 0:
            return p
    return None


def track_path(key: str) -> Path | None:
    """His own file for this track when he uploaded one, else the built-in track. None = no music."""
    if key not in {k for k, _, _ in TRACKS}:
        return None
    return own_track(key) or (MUSIC_DIR / f"{key}.m4a")


def tracks() -> list[dict]:
    return [{"key": k, "label": label, "mood": mood, "own": bool(own_track(k)), "url": f"/videos/music/{k}"}
            for k, label, mood in TRACKS]


def replace_track(key: str, filename: str, data: bytes) -> None:
    """Use his own music file in place of a built-in track. He must have the right to use it."""
    if key not in {k for k, _, _ in TRACKS}:
        raise ValueError("Unknown track")
    ext = Path(filename or "").suffix.lower()
    if ext not in MUSIC_EXT:
        raise ValueError("Use an mp3, m4a, aac, wav or ogg music file")
    if not data or len(data) > MUSIC_MAX_BYTES:
        raise ValueError("That file is empty or too big (15 MB at most)")
    own_music_dir().mkdir(parents=True, exist_ok=True)
    reset_track(key)
    (own_music_dir() / f"{key}{ext}").write_bytes(data)
    db.log("video", f"Music track '{key}' replaced with your own file")


def reset_track(key: str) -> None:
    for ext in MUSIC_EXT:
        (own_music_dir() / f"{key}{ext}").unlink(missing_ok=True)


def clean_line(text: str) -> str:
    return " ".join((text or "").split())[:LINE_MAX]


# ---------- create ----------

def create(title: str, description: str, hashtags: str, slides: list[dict], uploads: list[bytes], music: str,
           per: int) -> int:
    """Save the request. slides: [{"kind": "product", "id": ..., "lines": [..]} or {"kind": "upload", "index": n,
    "lines": [..]}] in the order he set; uploads are the files the "upload" slides point to.
    The caller starts make(vid) in the background."""
    from . import studio, ytmeta
    title = " ".join(title.split())[:ytmeta.TITLE_MAX]
    tags = ytmeta.clean_tags(hashtags) if hashtags.strip() else []
    per = per if per in PER_CHOICES else DEFAULT_PER
    music = music if track_path(music) else ""
    plan, product_ids = [], []
    for s in slides[:MAX_PICTURES]:
        lines = [clean_line(x) for x in (s.get("lines") or [])][:3]
        lines += [""] * (3 - len(lines))
        if s.get("kind") == "product" and str(s.get("id") or "").strip():
            item = {"kind": "product", "id": str(s["id"]).strip(), "lines": lines}
            if isinstance(s.get("pic"), int) and s["pic"] > 0:
                item["pic"] = s["pic"]      # which of the product's site pictures (0 = main one)
            plan.append(item)
            product_ids.append(str(s["id"]).strip())
        elif s.get("kind") == "upload" and isinstance(s.get("index"), int) and 0 <= s["index"] < len(uploads):
            plan.append({"kind": "upload", "index": s["index"], "lines": lines})
    if not plan:
        raise ValueError("Choose at least one picture")
    name = title or next((p["lines"][0] for p in plan if p["lines"][0]), "") or "Picture video"
    today = datetime.now(config.TZ).date().isoformat()
    with db.connect() as c:
        vid = c.execute(
            "INSERT INTO videos(day,product_id,product_name,title,script,description,tags,status,source,price,images,"
            "product_ids,slides,music,per,progress,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (today, product_ids[0] if product_ids else "", name[:120], title, "", description.strip()[:4500],
             json.dumps(tags), "making", SOURCE, "", "[]", json.dumps(product_ids), json.dumps(plan), music, str(per),
             "0", db.iso(), db.iso())).lastrowid
    d = video.images_dir(vid)
    d.mkdir(parents=True, exist_ok=True)
    for p in plan:
        if p["kind"] == "upload":
            try:
                (d / f"up{p['index'] + 1}.jpg").write_bytes(studio._as_jpeg(uploads[p["index"]]))
            except Exception as e:
                log.warning("upload is not a picture: %s", e)
    db.log("video", f"New picture video requested: {name}")
    return vid


async def _product_picture(pid: str, pic: int = 0) -> bytes | None:
    """The product's store picture (number pic when it has that many, else the main one), else the first picture
    added in the Knowledge base."""
    with db.connect() as c:
        row = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not row:
        return None
    urls = library.zoho_image_urls(row)
    url = urls[pic] if 0 <= pic < len(urls) else (urls[0] if urls else "")
    if url:
        try:
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                r = await client.get(url)
            if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
                return r.content
        except httpx.HTTPError as e:
            log.warning("product picture download failed: %s", e)
    for f in library.list_files(pid):
        if f["mime"].startswith("image/") and library.file_path(f).exists():
            return library.file_path(f).read_bytes()
    return None


def work_dir(vid: int) -> Path:
    return config.DATA_DIR / "videos" / f"slides-{vid}"


def progress(vid: int) -> int:
    p = work_dir(vid) / "progress.txt"
    try:
        return int(p.read_text().strip() or 0)
    except (OSError, ValueError):
        return 0


def queue_position(vid: int) -> int:
    """0 = being made now or not waiting; n = n videos before it."""
    with db.connect() as c:
        rows = [r["id"] for r in c.execute("SELECT id FROM videos WHERE source=? AND status='making' ORDER BY id",
                                           (SOURCE,))]
    return rows.index(vid) if vid in rows else 0


async def make(vid: int) -> None:
    """Background: get the pictures, then draw and encode the video (one at a time)."""
    from . import studio, ytmeta
    async with _lock:
        v = video.get(vid)
        if not v or v["status"] != "making":
            return
        work = work_dir(vid)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        try:
            plan = json.loads(v["slides"] or "[]")
            d = video.images_dir(vid)
            d.mkdir(parents=True, exist_ok=True)
            slides, names, missing = [], [], 0
            for n, p in enumerate(plan):
                if p["kind"] == "product":
                    f = d / f"p{n + 1}.jpg"
                    if not f.exists():
                        data = await _product_picture(p["id"], int(p.get("pic") or 0))
                        if data:
                            try:
                                f.write_bytes(await asyncio.to_thread(studio._as_jpeg, data))
                            except Exception as e:
                                log.warning("product picture unusable: %s", e)
                else:
                    f = d / f"up{p['index'] + 1}.jpg"
                if f.exists():
                    slides.append({"path": str(f), "lines": p["lines"]})
                    names.append(f.name)
                else:
                    missing += 1
            if not slides:
                raise RuntimeError("None of the pictures could be loaded")
            video.update(vid, images=json.dumps(names))
            # YouTube details he left empty: plain ones, without Claude (this video costs nothing)
            tags = json.loads(v["tags"] or "[]")
            if not (v["title"] or "").strip() or not (v["description"] or "").strip() or not tags:
                lines = ". ".join(x for s in plan for x in s["lines"] if x)
                cats = []
                with db.connect() as c:
                    for pid in json.loads(v["product_ids"] or "[]")[:4]:
                        r = c.execute("SELECT category FROM products WHERE id=?", (pid,)).fetchone()
                        if r and r["category"]:
                            cats.append(r["category"])
                meta = ytmeta.fallback(v["product_name"], lines, sorted(set(cats)))
                video.update(vid, title=(v["title"] or "").strip() or meta["title"],
                             description=(v["description"] or "").strip() or meta["description"],
                             tags=json.dumps(tags or meta["tags"]))
            s = db.all_settings()
            music = track_path(v["music"] or "")
            job = {"out": str(video.ad_path(vid)), "progress": str(work / "progress.txt"), "slides": slides,
                   "per": int(v["per"] or DEFAULT_PER), "music": str(music) if music else "",
                   "phone": s.get("ad_phone") or "93155 45821", "website": s.get("ad_website") or "www.arambhika.com",
                   "shift": vid % 6}
            (work / "job.json").write_text(json.dumps(job))
            video.ad_path(vid).parent.mkdir(parents=True, exist_ok=True)
            await _run(work)
            note = f"{missing} picture(s) could not be loaded and were left out." if missing else ""
            video.update(vid, status="ready", ad_status="done", ad_error="", error=note, progress="100")
            db.log("video", f"Picture video ready in the Library: {v['product_name']}")
            db.notify("info", f"Video ready in the Library: {v['product_name']}", f"/videos/library#v{vid}")
        except Exception as e:
            log.exception("picture video failed")
            video.ad_path(vid).unlink(missing_ok=True)
            video.update(vid, status="failed", error=str(e)[:400])
            db.log("error", f"Could not make the picture video '{v['product_name']}': {e}")
            db.notify("alert", f"Could not make the video '{v['product_name']}': {e}", f"/videos/library#v{vid}")
        finally:
            for f in ("job.json", "error.txt"):
                (work / f).unlink(missing_ok=True)


async def _run(work: Path) -> None:
    root = str(Path(__file__).resolve().parent.parent)
    cmd = [sys.executable, "-m", "agent.slideshow", str(work / "job.json")]
    nice = shutil.which("nice")
    if nice:   # keep the dashboard and WhatsApp replies quick while it encodes
        cmd = [nice, "-n", "10", *cmd]
    proc = await asyncio.create_subprocess_exec(*cmd, cwd=root, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), RENDER_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError("Making the video took too long")
    if proc.returncode != 0:
        reason = (work / "error.txt").read_text() if (work / "error.txt").exists() else ""
        raise RuntimeError(reason or err.decode("utf-8", "replace").strip()[-300:] or f"exit {proc.returncode}")


def pending() -> list[int]:
    """After a restart: picture videos that were waiting or being made; they start again (they cost nothing)."""
    with db.connect() as c:
        return [r["id"] for r in c.execute("SELECT id FROM videos WHERE source=? AND status='making' ORDER BY id",
                                           (SOURCE,))]
