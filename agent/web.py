"""Dashboard and webhook (FastAPI)."""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import subprocess
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse,
                               Response)
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from . import (auth, autovideo, ytstats, lang, tts, brain, cardmaker, config, core, costs, db, faces, guard, instagram, jobs, tools, library, media, nonai, slideshow, replies, studio, thumbs, video, whatsapp,
               website, youtube, ytmeta, zoho)

log = logging.getLogger("agent")
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")
PUBLIC = ("/login", "/reset", "/setup", "/health", "/webhook/", "/static/", "/favicon.ico")
_bg: set[asyncio.Task] = set()


def _local(ts: str | None) -> str:
    if not ts:
        return ""
    try:
        dt = datetime.fromisoformat(ts).astimezone(config.TZ)
    except ValueError:
        return ts
    today = datetime.now(config.TZ).date()
    return (dt.strftime("%H:%M") if dt.date() == today else dt.strftime("%d %b %H:%M")) + " IST"


def _local_day(ts: str | None) -> str:
    """Date only, in India time (a UTC time near midnight belongs to the next Indian day)."""
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(config.TZ).strftime("%d %b %Y")
    except ValueError:
        return ts[:10]


templates.env.filters["local"] = _local   # every time on the dashboard is shown in India time (IST)
templates.env.filters["local_day"] = _local_day
templates.env.globals["ist_now"] = lambda: datetime.now(config.TZ).strftime("%d %b %H:%M IST")
templates.env.filters["fromjson"] = lambda s: json.loads(s or "{}")
templates.env.filters["hashtags"] = lambda s: ytmeta.hashtag_line(json.loads(s or "[]"))


def _wa_html(text: str):
    """Show a WhatsApp message the way the customer sees it: *bold*, _italic_, clickable links."""
    import re
    from markupsafe import Markup, escape
    if (text or "").strip() == "[unsupported]":  # older rows, saved before we kept WhatsApp's reason
        text = ("[message WhatsApp did not pass on: usually a view-once photo, a poll, an event or a new kind of "
                "message. Only visible on the phone.]")
    t = str(escape(text or ""))
    t = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<b>\1</b>", t)
    t = re.sub(r"(?<![\w_])_([^_\n]+)_(?![\w_])", r"<i>\1</i>", t)
    t = re.sub(r"(https?://[^\s<]+)", r'<a href="\1" target="_blank" rel="noopener">\1</a>', t)
    return Markup(t)


templates.env.filters["wa"] = _wa_html


@functools.lru_cache
def _design_file(name: str) -> Markup:
    """Our own CSS or script, to put inside the page."""
    return Markup((HERE / "static" / name).read_text(encoding="utf-8") + "\n")


templates.env.globals["design_file"] = _design_file


def version() -> str:
    try:
        return subprocess.run(["git", "-C", str(config.REPO_DIR), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=5).stdout.strip() or "dev"
    except Exception:
        return "dev"


VERSION = version()


async def _product_loop() -> None:
    await asyncio.sleep(30)
    while True:
        try:
            await website.sync_products()
        except Exception as e:
            db.log("error", f"Product refresh from arambhika.com failed: {e}")
        await asyncio.sleep(24 * 3600)  # every day (and at every restart); the Refresh button does it now


def _domain_webhook_url() -> str:
    """The server's own address from the install settings (DOMAIN=...)."""
    try:
        for line in Path("/etc/arambhika/deploy.conf").read_text().splitlines():
            if line.startswith("DOMAIN=") and line[7:].strip():
                return f"https://{line[7:].strip()}/webhook/whatsapp"
    except OSError:
        pass
    return ""


async def check_webhook(fix: bool = True) -> str:
    """Make sure WhatsApp sends incoming messages to this server, and fix what is wrong."""
    # The install address comes first: the dashboard also opens on other names, and Meta must stay on one address.
    url = _domain_webhook_url() or db.get_setting("public_webhook_url")
    if not url or not config.is_set("WA_ACCESS_TOKEN"):
        return "unknown (open the dashboard once so the server knows its address)"
    r = await whatsapp.check_and_fix(url, fix)
    if r["fixed"]:
        text = "Fixed WhatsApp delivery: " + "; ".join(r["fixed"]) + "."
        db.log("error", text)
        db.notify("alert", text + " Send a test message.", "/activity")
    elif r["ok"]:
        text = "WhatsApp is set to send messages to this server"
    else:
        text = "WhatsApp delivery has a problem (details below)"
        db.log("error", text + ": " + " | ".join(r["lines"]))
    db.set_setting("webhook_check", {"ok": r["ok"], "at": db.iso(), "text": text, "lines": r["lines"]})
    return text


async def _webhook_loop() -> None:
    await asyncio.sleep(45)
    while True:
        try:
            await check_webhook()
        except Exception as e:
            db.set_setting("webhook_check", {"ok": False, "at": db.iso(), "text": f"Could not check: {e}"})
            db.log("error", f"WhatsApp webhook check failed: {e}")
        await asyncio.sleep(600)


async def _video_loop() -> None:
    await asyncio.sleep(20)
    n = 0
    while True:
        try:
            await video.daily_tick()
            await studio.run_due()
            await autovideo.tick()
            await ytstats.daily()
            await jobs.tick()
            if n % 360 == 0 and config.is_set("YOUTUBE_REFRESH_TOKEN"):
                await video.refresh_stats()
            if n % 5 == 0:
                _check_faces()
        except Exception as e:
            log.exception("video loop")
            db.log("error", f"Video loop: {e}")
        n += 1
        await asyncio.sleep(60)


async def _warm_heygen() -> None:
    """Load the HeyGen presenter and voice lists once at start, so the picker page opens fast.
    Also shortens scripts written before the 30-second rule."""
    await asyncio.sleep(30)
    with db.connect() as c:
        long = [r["id"] for r in c.execute("SELECT id, script FROM videos WHERE status IN ('script_ready','failed') "
                                           "AND script!='' AND video_url=''") if video.word_count(r["script"]) > video.MAX_WORDS]
    for vid in long:
        try:
            await video.shorten_waiting(vid)
        except Exception as e:
            db.log("error", f"Could not shorten video {vid}: {e}")
    if config.is_set("HEYGEN_API_KEY"):
        age = video.choices_age()
        if age is None or age > CHOICES_TTL:
            _refresh("heygen_choices", lambda: video.heygen_choices(force=True))


VIDEO_LANGUAGE = ("Simple Indian English with a few everyday Hindi words (light Hinglish), "
                  "easy for an Indian English voice to read aloud")


@asynccontextmanager
async def lifespan(app: FastAPI):
    config.load()
    config.ensure_generated()
    db.init()
    video.init()
    video.load_saved_choices()   # presenter lists from the last run, so pages show them at once
    studio.init()
    autovideo.init()
    ytstats.init()
    costs.init()
    studio.restart_cleanup()
    core.init()
    tools.init()
    if not db.get_setting("audience_everyone_done"):
        # Saurabh asked on 14 Dec 2026 for automatic replies to everyone. One time only; Settings can change it back.
        db.set_setting("audience", "everyone")
        db.set_setting("audience_everyone_done", True)
        db.log("system", "Replies switched to everyone who messages us (as asked). Change it in Settings.")
    hidden = db.collapse_duplicate_alerts()
    if hidden:
        db.log("system", f"Hid {hidden} repeated copies of the same alert")
    if not db.get_setting("engine_auto_done"):
        # Public HeyGen presenters may not offer Avatar III; use the cheapest engine each presenter allows.
        if db.get_setting("heygen_engine") in ("avatar_iii", "default"):
            db.set_setting("heygen_engine", "auto")
        db.set_setting("engine_auto_done", True)
    if not db.get_setting("video_daily_on_done"):
        # Saurabh's plan is one Short a day, approve-first. One time only; Presenter & settings can turn it off.
        db.set_setting("video_daily", True)
        if db.get_setting("video_language") == "Hinglish (Hindi in Latin letters mixed with English)":
            db.set_setting("video_language", VIDEO_LANGUAGE)
        db.set_setting("video_daily_on_done", True)
        db.log("video", "Daily video scripts switched on (approve-first). Change it on YouTube > Presenter & settings.")
    with db.connect() as c:   # an ad version cut short by a restart: make it again
        unfinished = [r["id"] for r in c.execute("SELECT id FROM videos WHERE ad_status='making' AND status='ready'")]
    for vid in unfinished:
        video.start_ad(vid)
    for vid in nonai.pending():   # picture videos cut short by a restart: make them again (no cost)
        _spawn(nonai.make(vid))
    tasks = [asyncio.create_task(_product_loop()), asyncio.create_task(_video_loop()),
             asyncio.create_task(_webhook_loop()), asyncio.create_task(_warm_heygen())]
    db.log("system", f"Agent started (version {VERSION})")
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
app.add_middleware(GZipMiddleware, minimum_size=1000)


@app.middleware("http")
async def timing(request: Request, call_next):
    """Note slow pages in the Activity log so slowness can be traced from the dashboard."""
    start = time.perf_counter()
    response = await call_next(request)
    took = time.perf_counter() - start
    path = request.url.path
    if took > 2 and not path.startswith(("/webhook/", "/static/")) and request.method == "GET":
        db.log("system", f"Slow page {path}: {took:.1f}s")
    if path.startswith("/static/"):
        # Never let a browser keep a failed answer, or the page stays unstyled for a week.
        ok = response.status_code in (200, 206, 304)
        response.headers["Cache-Control"] = "public, max-age=604800" if ok else "no-store"
    return response


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if auth.login_required() and not path.startswith(PUBLIC) and not auth.session_ok(request.cookies.get(auth.COOKIE)):
        if path.startswith("/api/"):
            return JSONResponse({"error": "login required"}, status_code=401)
        dest = "/setup" if not db.get_setting("password_hash") else "/login"
        return RedirectResponse(dest, status_code=303)
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


def public_webhook_url(request: Request) -> str:
    base = str(request.base_url).rstrip("/").replace("http://", "https://")
    return f"{base}/webhook/whatsapp"


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    if "testserver" not in str(request.base_url) and db.get_setting("public_webhook_url") != public_webhook_url(request):
        db.set_setting("public_webhook_url", public_webhook_url(request))
    with db.connect() as c:
        unseen = c.execute("SELECT COUNT(*) FROM notifications WHERE seen=0").fetchone()[0]
        pending = c.execute("SELECT COUNT(*) FROM messages WHERE status='pending'").fetchone()[0]
        try:
            open_questions = c.execute("SELECT COUNT(*) FROM questions WHERE status='open'").fetchone()[0]
        except Exception:
            open_questions = 0
    ctx.setdefault("open_questions", open_questions)
    ctx.update(request=request, settings=db.all_settings(), unseen=unseen, pending=pending, version=VERSION,
               flash=request.query_params.get("msg", ""))
    return templates.TemplateResponse(request, name, ctx)


def back(url: str, msg: str = "") -> RedirectResponse:
    from urllib.parse import quote
    url, hash_, frag = url.partition("#")
    sep = "&" if "?" in url else "?"
    return RedirectResponse((f"{url}{sep}msg={quote(msg)}" if msg else url) + hash_ + frag, status_code=303)


def _spawn(coro) -> None:
    async def guarded():
        try:
            await coro
        except Exception as e:  # background work must never fail silently
            log.exception("background task failed")
            db.log("error", f"Background task failed: {type(e).__name__}: {e}")
            db.notify("alert", f"Something failed in the background: {e}", "/activity?kind=problems")
    t = asyncio.create_task(guarded())
    _bg.add(t)
    t.add_done_callback(_bg.discard)


# ----- slow outside services: never make a page wait for them -----
# HeyGen, YouTube and Zoho can take many seconds (HeyGen's presenter list is dozens of pages). Pages show the
# last copy at once and fetch a fresh one in the background; only when there is no copy at all does a page wait,
# and then only a few seconds. A fetch is never cancelled half way, so the next visit has the result.

CHOICES_TTL = 6 * 3600


def _check_faces() -> int:
    """Start checking presenter photos for Indian looks in the background. Returns how many are still unchecked."""
    looks = (video._choices_cache.get("data") or ([], []))[0]
    if not looks or not config.is_set("ANTHROPIC_API_KEY"):
        return 0
    left = len(faces.pending(looks))
    if left:
        _refresh("faces", lambda: faces.check(looks))
    return left
_running: dict[str, asyncio.Task] = {}
_fast_cache: dict[str, tuple[float, object]] = {}
_last_error: dict[str, str] = {}


def _refresh(key: str, make) -> asyncio.Task:
    """Start make() in the background unless it is already running for this key."""
    task = _running.get(key)
    if task and not task.done():
        return task

    async def run():
        try:
            value = await asyncio.wait_for(make(), 300)
            _fast_cache[key] = (time.time(), value)
            _last_error.pop(key, None)
            return value
        except Exception as e:
            _last_error[key] = str(e) or type(e).__name__
            log.warning("background refresh %s failed: %s", key, e)
            raise
    task = asyncio.create_task(run())
    task.add_done_callback(lambda t: t.cancelled() or t.exception())   # don't warn "exception never retrieved"
    _running[key] = task
    return task


async def _fast(key: str, make, ttl: float, default, wait: float = 3.0):
    """(value, error): the last copy at once (refreshed in the background when older than ttl); with no copy, wait
    up to `wait` seconds for the first one."""
    hit = _fast_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1], ""
    task = _refresh(key, make)
    if hit:
        return hit[1], ""
    try:
        return await asyncio.wait_for(asyncio.shield(task), wait), ""
    except asyncio.TimeoutError:
        return default, "still loading, refresh in a minute"
    except Exception as e:
        return default, str(e) or type(e).__name__


async def _heygen_lists(wait: float = 4.0, force: bool = False):
    """HeyGen presenters and voices: ((looks, voices), error) from the saved copy, refreshed in the background."""
    age = video.choices_age()
    if force or age is None or age > CHOICES_TTL:
        task = _refresh("heygen_choices", lambda: video.heygen_choices(force=age is not None or force))
    else:
        task = None
    if age is not None and not force:
        return video._choices_cache["data"], ""
    if force:
        return (video._choices_cache.get("data") or ([], [])), ""
    try:
        return await asyncio.wait_for(asyncio.shield(task), wait), ""
    except asyncio.TimeoutError:
        return ([], []), "still loading from HeyGen, refresh in a minute"
    except Exception as e:
        return ([], []), str(e) or type(e).__name__


# ---------------- public ----------------

@app.get("/health")
async def health():
    return {"ok": True, "version": VERSION}


@app.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    if not auth.login_required():
        return RedirectResponse("/", status_code=303)
    if db.get_setting("password_hash"):
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "setup.html", {"error": ""})


@app.post("/setup")
async def setup_submit(request: Request, code: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    ip = request.client.host if request.client else "?"
    if db.get_setting("password_hash"):
        return RedirectResponse("/login", status_code=303)
    error = ""
    if auth.locked_out(ip):
        error = "Too many tries. Wait 15 minutes."
    elif not auth.setup_code_ok(code):
        auth.record_failure(ip)
        error = "Setup code is wrong."
    elif len(password) < 10 or password != password2:
        error = "Password must be at least 10 characters and both boxes must match."
    if error:
        return templates.TemplateResponse(request, "setup.html", {"error": error}, status_code=400)
    db.set_setting("password_hash", auth.hash_secret(password))
    db.log("system", "Dashboard password set")
    resp = back("/", "Welcome! Your password is set.")
    resp.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.MAX_AGE, httponly=True,
                    secure=request.url.scheme == "https", samesite="lax")
    return resp


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if not auth.login_required():
        return RedirectResponse("/", status_code=303)
    if not db.get_setting("password_hash"):
        return RedirectResponse("/setup", status_code=303)
    return templates.TemplateResponse(request, "login.html", {"error": ""})


@app.post("/login")
async def login_submit(request: Request, password: str = Form(...)):
    ip = request.client.host if request.client else "?"
    if auth.locked_out(ip):
        return templates.TemplateResponse(request, "login.html", {"error": "Too many tries. Wait 15 minutes."}, status_code=429)
    if not auth.check_secret(password, db.get_setting("password_hash")):
        auth.record_failure(ip)
        db.log("security", f"Failed login from {ip}")
        return templates.TemplateResponse(request, "login.html", {"error": "Wrong password."}, status_code=401)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.MAX_AGE, httponly=True,
                    secure=request.url.scheme == "https", samesite="lax")
    return resp


@app.get("/reset", response_class=HTMLResponse)
async def reset_page(request: Request):
    if not db.get_setting("password_hash"):
        return RedirectResponse("/setup", status_code=303)
    return templates.TemplateResponse(request, "reset.html", {"error": "", "phone": db.get_setting("ad_phone"),
                                                               "has_owner": bool(auth.owner_phone())})


@app.post("/reset")
async def reset_submit(request: Request, code: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    ip = request.client.host if request.client else "?"
    error = ""
    if auth.locked_out(ip):
        error = "Too many tries. Wait 15 minutes."
    elif len(password) < 10 or password != password2:
        error = "Password must be at least 10 characters and both boxes must match."
    elif not (auth.use_reset_code(code) or auth.setup_code_ok(code)):
        auth.record_failure(ip)
        db.log("security", f"Wrong password reset code from {ip}")
        error = "That code is wrong or too old. Send RESET on WhatsApp again for a new one."
    if error:
        return templates.TemplateResponse(request, "reset.html", {"error": error, "phone": db.get_setting("ad_phone"),
                                                                   "has_owner": bool(auth.owner_phone())},
                                          status_code=400)
    db.set_setting("password_hash", auth.hash_secret(password))
    db.log("security", f"Dashboard password was reset from {ip}")
    db.notify("alert", "Your dashboard password was reset. If this was not you, reset it again now.", "/settings")
    resp = back("/", "New password saved. You are logged in.")
    resp.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.MAX_AGE, httponly=True,
                    secure=request.url.scheme == "https", samesite="lax")
    return resp


@app.post("/logout")
async def logout():
    resp = RedirectResponse("/login" if auth.login_required() else "/", status_code=303)
    resp.delete_cookie(auth.COOKIE)
    return resp


# ---------------- WhatsApp webhook ----------------

@app.get("/webhook/whatsapp")
async def wa_verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == config.get("WA_VERIFY_TOKEN"):
        return PlainTextResponse(q.get("hub.challenge", ""))
    return PlainTextResponse("forbidden", status_code=403)


@app.post("/webhook/whatsapp")
async def wa_receive(request: Request):
    body = await request.body()
    if not whatsapp.valid_signature(body, request.headers.get("X-Hub-Signature-256")):
        db.log("security", "Rejected WhatsApp webhook with a bad or missing signature")
        return PlainTextResponse("bad signature", status_code=401)
    try:
        payload = json.loads(body)
    except ValueError:
        db.log("error", "Meta sent a WhatsApp webhook that was not valid JSON")
        return PlainTextResponse("bad json", status_code=400)
    info = whatsapp.summarize(payload)
    db.set_setting("last_webhook", {"at": db.iso(), **info})
    msgs = whatsapp.parse(payload)
    if info["messages"] and not msgs:
        db.log("error", f"Meta sent {info['messages']} WhatsApp message(s) the agent could not read: {body[:300]!r}")
    own = config.get("WA_PHONE_NUMBER_ID")
    for msg in msgs:
        if own and msg.number_id and msg.number_id != own:
            db.log("whatsapp", f"Message came in under phone number id {msg.number_id} (ours is {own}); "
                               "answering it anyway from our number")
        _spawn(replies.handle_inbound(msg))
    return PlainTextResponse("ok")


# ---------------- dashboard ----------------

@app.get("/")
async def home(request: Request):
    qs = request.url.query
    return RedirectResponse(f"/chats?{qs}" if qs else "/chats", status_code=303)


@app.get("/alerts", response_class=HTMLResponse)
async def overview(request: Request):
    since = db.start_of_day_utc()
    with db.connect() as c:
        notes = c.execute("SELECT * FROM notifications ORDER BY id DESC LIMIT 15").fetchall()
        stats = {
            "in_today": c.execute("SELECT COUNT(*) FROM messages WHERE direction='in' AND created_at>=?", (since,)).fetchone()[0],
            "sent_today": db.sent_today(),
            "contacts": c.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],
            "hot": c.execute("SELECT COUNT(*) FROM contacts WHERE lead_score>=?", (db.get_setting("hot_lead_score"),)).fetchone()[0],
            "products": c.execute("SELECT COUNT(*) FROM products").fetchone()[0],
        }
        leads = c.execute("SELECT * FROM contacts WHERE lead_score>=? ORDER BY last_message_at DESC LIMIT 5",
                          (db.get_setting("hot_lead_score"),)).fetchall()
    missing = [label for name, label, _ in config.KEYS
               if not name.startswith(("HEYGEN", "YOUTUBE", "INSTAGRAM", "META_WABA")) and not config.is_set(name)]
    return render(request, "overview.html", notes=notes, stats=stats, leads=leads, missing=missing)


@app.post("/notifications/seen")
async def notifications_seen():
    with db.connect() as c:
        c.execute("UPDATE notifications SET seen=1 WHERE seen=0")
    return back("/alerts")


@app.get("/api/notify")
async def api_notify(after: int = 0):
    with db.connect() as c:
        rows = c.execute("SELECT id,level,text,link FROM notifications WHERE id>? ORDER BY id LIMIT 20", (after,)).fetchall()
        unseen = c.execute("SELECT COUNT(*) FROM notifications WHERE seen=0").fetchone()[0]
        pending = c.execute("SELECT COUNT(*) FROM messages WHERE status='pending'").fetchone()[0]
        last = c.execute("SELECT COALESCE(MAX(id),0) FROM notifications").fetchone()[0]
    return {"items": [dict(r) for r in rows], "unseen": unseen, "pending": pending, "last": last}


@app.post("/kill")
async def kill_switch(on: str = Form(...)):
    value = on == "1"
    db.set_setting("kill_switch", value)
    db.log("system", f"Kill switch {'ON: automatic sending stopped' if value else 'OFF'}")
    return back("/alerts", "Kill switch is ON. Nothing will be sent automatically." if value else "Kill switch is off.")


# ----- chats -----

@app.get("/chats", response_class=HTMLResponse)
async def chats(request: Request, q: str = ""):
    with db.connect() as c:
        rows = c.execute(
            "SELECT c.*, (SELECT body FROM messages m WHERE m.phone=c.phone ORDER BY id DESC LIMIT 1) AS last_body, "
            "(SELECT COUNT(*) FROM messages m WHERE m.phone=c.phone AND m.status='pending') AS pending_count "
            "FROM contacts c WHERE c.phone LIKE ? OR c.name LIKE ? ORDER BY c.last_message_at DESC LIMIT 200",
            (f"%{q}%", f"%{q}%")).fetchall()
    return render(request, "chats.html", rows=rows, q=q)


@app.get("/chats/{phone}", response_class=HTMLResponse)
async def chat(request: Request, phone: str):
    contact = db.get_contact(phone)
    if not contact:
        return back("/chats", "Chat not found")
    db.update_contact(phone, unread=0)
    allowed, reason = guard.can_send(phone, manual=True)
    with db.connect() as c:
        files = c.execute("SELECT f.id, f.label, COALESCE(p.name, f.product_id) AS product FROM product_files f "
                          "LEFT JOIN products p ON p.id=f.product_id ORDER BY product, f.id LIMIT 300").fetchall()
    return render(request, "chat.html", c=contact, msgs=db.history(phone, 200), can_send=allowed, reason=reason,
                  window=db.within_service_window(phone), files=files)


@app.post("/chats/{phone}/send")
async def chat_send(phone: str, text: str = Form(...)):
    ok, info = await replies.send_manual(phone, text.strip())
    return back(f"/chats/{phone}", "Sent" if ok else f"Not sent: {info}")


@app.post("/chats/{phone}/takeover")
async def chat_takeover(phone: str, on: str = Form(...)):
    db.update_contact(phone, takeover=1 if on == "1" else 0)
    db.log("whatsapp", f"{'You took over' if on == '1' else 'Agent resumed'} chat {phone}")
    return back(f"/chats/{phone}", "You are handling this chat. The agent will stay quiet." if on == "1" else "Agent is back on this chat.")


@app.post("/chats/{phone}/redraft")
async def chat_redraft(phone: str):
    _spawn(replies.respond(phone))
    return back(f"/chats/{phone}", "Drafting a new reply. Refresh in a few seconds.")


@app.post("/chats/{phone}/notes")
async def chat_notes(phone: str, notes: str = Form(""), clear: str = Form("")):
    db.update_contact(phone, notes="" if clear else notes.strip()[:2000])
    return back(f"/chats/{phone}", "Cleared what the agent remembers" if clear else "Saved")


@app.post("/chats/{phone}/lead")
async def chat_lead(phone: str, status: str = Form(...)):
    db.update_contact(phone, lead_status=status)
    return back(f"/chats/{phone}", "Lead status saved")


@app.post("/messages/{mid}/approve")
async def approve(mid: int, text: str = Form(""), next: str = Form("/approvals")):
    ok, info = await replies.send(mid, manual=True, edited_text=text or None)
    return back(next, "Sent" if ok else f"Not sent: {info}")


@app.post("/messages/{mid}/reject")
async def reject(mid: int, next: str = Form("/approvals")):
    m = db.get_message(mid)
    if m and m["status"] in ("pending", "blocked", "failed"):
        db.update_message(mid, status="rejected")
        db.log("whatsapp", f"Rejected draft to {m['phone']}")
    return back(next, "Draft rejected")


@app.post("/messages/{mid}/save-faq")
async def save_faq(mid: int):
    m = db.get_message(mid)
    if not m:
        return back("/kb", "Message not found")
    with db.connect() as c:
        q = c.execute("SELECT body FROM messages WHERE phone=? AND direction='in' AND id<? ORDER BY id DESC LIMIT 1",
                      (m["phone"], mid)).fetchone()
        c.execute("INSERT INTO kb(kind,title,body,updated_at) VALUES('faq',?,?,?)",
                  ((q["body"] if q else "Question")[:120], m["body"], db.iso()))
    return back("/kb", "Saved as FAQ. Edit it below if needed.")


@app.get("/approvals", response_class=HTMLResponse)
async def approvals(request: Request):
    with db.connect() as c:
        rows = c.execute("SELECT m.*, c.name, c.lead_score FROM messages m JOIN contacts c ON c.phone=m.phone "
                         "WHERE m.status IN ('pending','blocked','failed') AND m.direction='out' ORDER BY m.id DESC").fetchall()
    return render(request, "approvals.html", rows=rows)


@app.get("/leads", response_class=HTMLResponse)
async def leads(request: Request):
    with db.connect() as c:
        rows = c.execute("SELECT * FROM contacts WHERE lead_score>0 ORDER BY lead_score DESC, last_message_at DESC LIMIT 300").fetchall()
    return render(request, "leads.html", rows=rows)


# ----- knowledge base -----

@app.get("/kb", response_class=HTMLResponse)
async def kb(request: Request):
    with db.connect() as c:
        rows = c.execute("SELECT * FROM kb ORDER BY CASE kind WHEN 'profile' THEN 0 WHEN 'tone' THEN 1 "
                         "WHEN 'policy' THEN 2 WHEN 'faq' THEN 3 ELSE 4 END, id").fetchall()
    return render(request, "kb.html", rows=rows, test=None)


@app.post("/kb/save")
async def kb_save(id: int = Form(0), kind: str = Form("faq"), title: str = Form(...), body: str = Form(...),
                  active: str = Form("1")):
    with db.connect() as c:
        if id:
            c.execute("UPDATE kb SET kind=?,title=?,body=?,active=?,updated_at=? WHERE id=?",
                      (kind, title.strip(), body.strip(), int(active == "1"), db.iso(), id))
        else:
            c.execute("INSERT INTO kb(kind,title,body,active,updated_at) VALUES(?,?,?,?,?)",
                      (kind, title.strip(), body.strip(), int(active == "1"), db.iso()))
    db.log("kb", f"Knowledge saved: {title}")
    return back("/kb", "Saved")


@app.post("/kb/{kid}/delete")
async def kb_delete(kid: int):
    with db.connect() as c:
        c.execute("DELETE FROM kb WHERE id=?", (kid,))
    return back("/kb", "Deleted")


@app.post("/kb/test", response_class=HTMLResponse)
async def kb_test(request: Request, question: str = Form(...)):
    try:
        result = await brain.draft_reply(None, question)
    except Exception as e:
        result = {"error": str(e)}
    with db.connect() as c:
        rows = c.execute("SELECT * FROM kb ORDER BY kind, id").fetchall()
    return render(request, "kb.html", rows=rows, test={"q": question, "r": result})


# ----- products (inside the knowledge base) -----

@app.get("/products")
async def products_old(q: str = ""):
    from urllib.parse import quote
    return RedirectResponse(f"/kb/products?q={quote(q)}" if q else "/kb/products", status_code=303)


@app.get("/kb/products", response_class=HTMLResponse)
async def products(request: Request, q: str = "", cat: str = ""):
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM products WHERE (name LIKE ? OR category LIKE ?) AND (?='' OR category=?) "
            "ORDER BY category, name LIMIT 500", (f"%{q}%", f"%{q}%", cat, cat))]
        total = c.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        cats = [r[0] for r in c.execute("SELECT DISTINCT category FROM products WHERE category!='' ORDER BY category")]
    extra = library.extras([r["id"] for r in rows])
    for r in rows:
        x = extra.get(r["id"], {"notes": "", "files": []})
        r["picture"] = library.thumb_url(r["id"], library.picture_url(r, x["files"]))
        r["n_files"], r["has_notes"] = len(x["files"]), bool(x["notes"])
    return render(request, "products.html", rows=rows, q=q, cat=cat, cats=cats, total=total,
                  left_out=db.get_setting("kb_excluded_last") or "", last_sync=_local(db.get_setting("kb_last_sync") or ""))


@app.get("/kb/products/{pid}", response_class=HTMLResponse)
async def product_page(request: Request, pid: str):
    with db.connect() as c:
        p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return back("/kb/products", "Product not found. It may have been removed in Zoho.")
    files = library.list_files(pid)
    return render(request, "product.html", p=p, files=files, notes=library.get_notes(pid),
                  picture=library.picture_url(p, files), kind_of=library.kind_of,
                  pictures=library.zoho_image_urls(p), link=library.product_link(p))


@app.post("/kb/products/{pid}/notes")
async def product_notes(pid: str, notes: str = Form("")):
    library.save_notes(pid, notes)
    db.log("kb", f"Product notes saved for {pid}")
    return back(f"/kb/products/{pid}", "Saved")


@app.post("/kb/products/{pid}/files")
async def product_upload(pid: str, file: UploadFile = File(...), label: str = Form("")):
    try:
        library.check_name(file.filename or "")
        data = await file.read(library.MAX_BYTES + 1)
        library.add_file(pid, file.filename or "file", data, label)
    except ValueError as e:
        return back(f"/kb/products/{pid}#files", f"Not added: {e}")
    db.log("kb", f"File added to product {pid}: {file.filename}")
    return back(f"/kb/products/{pid}#files", "File added")


@app.post("/kb/files/{fid}/label")
async def product_file_label(fid: int, label: str = Form("")):
    f = library.get_file(fid)
    if not f:
        return back("/kb/products", "File not found")
    library.update_label(fid, label)
    return back(f"/kb/products/{f['product_id']}#files", "Saved")


@app.post("/kb/files/{fid}/delete")
async def product_file_delete(fid: int):
    f = library.delete_file(fid)
    if not f:
        return back("/kb/products", "File not found")
    db.log("kb", f"File deleted from product {f['product_id']}: {f['original_name']}")
    return back(f"/kb/products/{f['product_id']}#files", "File deleted")


@app.get("/kb/files/{fid}")
async def product_file(fid: int):
    f = library.get_file(fid)
    if not f or not library.file_path(f).exists():
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(library.file_path(f), media_type=f["mime"], filename=f["original_name"],
                        content_disposition_type="inline")


@app.get("/media/{mid}")
async def customer_media(mid: int, poster: int = 0):
    """A photo, file, voice note or video a customer sent on WhatsApp (dashboard only, never public)."""
    m = db.get_message(mid)
    if not m:
        return PlainTextResponse("not found", status_code=404)
    meta = json.loads(m["meta"] or "{}")
    p = media.poster_of(meta) if poster else media.path_of(meta)
    if not p:
        return PlainTextResponse("not found", status_code=404)
    rec = meta.get("media") or {}
    mime = "image/jpeg" if poster else rec.get("mime") or "application/octet-stream"
    # Only show pictures, sound and video inside the page; anything else downloads, so a file can't run as a page.
    inline = poster or mime.split("/")[0] in ("image", "audio", "video") or mime == "application/pdf"
    if mime in ("image/svg+xml", "text/html"):
        inline = False
    return FileResponse(p, media_type=mime, filename=rec.get("name") or p.name,
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"})


@app.post("/products/sync")
async def products_sync():
    try:
        n = await website.sync_products()
        return back("/kb/products", f"Refreshed {n} products from arambhika.com")
    except Exception as e:
        return back("/kb/products", f"Refresh failed: {e}")


# ----- videos (all shown on the YouTube page) -----

@app.get("/videos")
async def videos():
    return RedirectResponse("/videos/create", status_code=303)


async def _write_script(product_id: str | None = None) -> None:
    db.set_setting("video_writing_since", db.iso())
    try:
        await video.make_script(product_id)
    except Exception as e:
        db.log("error", f"Video script failed: {e}")
        db.notify("alert", f"Could not write a video script: {e}", "/videos/library")
    finally:
        db.set_setting("video_writing_since", "")


@app.post("/videos/new")
async def video_new(product_id: str = Form("")):
    if not config.is_set("ANTHROPIC_API_KEY"):
        return back("/videos/library", "Claude key missing (Keys page)")
    _spawn(_write_script(product_id.strip() or None))
    return back("/videos/library", "Writing a script now. It shows up here in about a minute.")


@app.post("/videos/{vid}/script")
async def video_script(vid: int, title: str = Form(...), script: str = Form(...), description: str = Form(...),
                       tags: str = Form(""), action: str = Form("save")):
    v = video.get(vid)
    if not v or v["status"] not in ("script_ready", "failed"):
        return back("/videos/library", "This video can't be changed now")
    video.update(vid, title=title.strip(), script=script.strip(), description=description.strip(),
                 tags=json.dumps(ytmeta.clean_tags(tags) if tags.strip() else []))
    if action == "reject":
        video.update(vid, status="rejected")
        return back("/videos/library", "Script rejected")
    if action == "render":
        if not config.is_set("HEYGEN_API_KEY"):
            return back(f"/videos/library#v{vid}", "HeyGen key missing (Keys page)")
        if (v["source"] or "") == "custom":   # product pictures, presenter holding it, logo, price
            video.update(vid, status="making", error="")
            _spawn(studio.make(vid))
        else:
            video.update(vid, status="rendering", error="")
            _spawn(video.render(vid))
        return back(f"/videos/library#v{vid}", "Sent to HeyGen. The video shows up here when ready (usually 3 to 10 minutes).")
    return back(f"/videos/library#v{vid}", "Saved")


@app.post("/videos/{vid}/details")
async def video_details(vid: int, title: str = Form(...), description: str = Form(...), tags: str = Form("")):
    """Change title, description and tags of a finished video before it is posted."""
    v = video.get(vid)
    if not v or v["status"] not in ("ready", "failed"):
        return back("/videos/library", "This video can't be changed now")
    video.update(vid, title=title.strip(), description=description.strip(),
                 tags=json.dumps(ytmeta.clean_tags(tags) if tags.strip() else []))
    return back(f"/videos/library#v{vid}", "Saved")


@app.post("/videos/{vid}/publish")
async def video_publish(vid: int, version: str = Form("ad")):
    v = video.get(vid)
    if not v or v["status"] not in ("ready", "failed") or not (v["heygen_id"] or video.library_file(vid)):
        return back("/videos/library", "This video can't be posted now")
    if v["ad_status"] == "making" and version != "plain":
        return back(f"/videos/library#v{vid}", "The ad version is still being made. Wait a few minutes, then post.")
    _spawn(video.publish(vid, plain=version == "plain"))
    return back(f"/videos/library#v{vid}", "Uploading to YouTube. It shows under Posted in a minute or two.")


@app.post("/videos/{vid}/ad")
async def video_make_ad(vid: int):
    """Make (or make again) the ad version of a finished video. No HeyGen cost."""
    v = video.get(vid)
    if not v or v["status"] not in ("ready", "failed") or not v["heygen_id"]:
        return back("/videos/library", "This video can't be changed now")
    if v["ad_status"] == "making":
        return back(f"/videos/library#v{vid}", "Already being made")
    video.start_ad(vid)
    return back(f"/videos/library#v{vid}", "Adding logo, product photo, facts and contact details. Takes 2 to 4 minutes; refresh to see it.")


@app.get("/videos/{vid}/ad.mp4")
async def video_ad_file(vid: int):
    path = video.ad_path(vid)
    if not path.exists():
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(path, media_type="video/mp4")


@app.post("/videos/{vid}/reject")
async def video_reject(vid: int):
    video.update(vid, status="rejected")
    return back("/videos/library", "Video rejected, nothing posted")


# ----- small cached pictures (see thumbs.py) -----

THUMB_CACHE = {"Cache-Control": "private, max-age=2592000"}


@app.get("/thumb/product/{pid}")
async def thumb_product(pid: str):
    with db.connect() as c:
        p = c.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return PlainTextResponse("not found", status_code=404)
    files = [f for f in library.list_files(pid) if f["mime"].startswith("image/")]
    url = library.picture_url(p, files)
    if not url:
        return PlainTextResponse("no picture", status_code=404)
    if url.startswith("/kb/files/"):
        f = next((x for x in files if url == f"/kb/files/{x['id']}"), None)
        small = await thumbs.from_file(library.file_path(f)) if f else None
    else:
        small = await thumbs.from_url(url)
    if small:
        return FileResponse(small, media_type="image/jpeg", headers=THUMB_CACHE)
    return RedirectResponse(url, status_code=302)   # could not shrink it: show the full picture


@app.get("/thumb/avatar/{aid}")
async def thumb_avatar(aid: str):
    looks = (video._choices_cache.get("data") or ([], []))[0]
    a = next((x for x in looks if x["id"] == aid), None)
    if not a or not a.get("image"):
        return PlainTextResponse("not found", status_code=404)
    small = await thumbs.from_url(a["image"])
    if small:
        return FileResponse(small, media_type="image/jpeg", headers=THUMB_CACHE)
    return RedirectResponse(a["image"], status_code=302)


@app.get("/videos/{vid}/poster.jpg")
async def video_poster(vid: int):
    path = video.library_file(vid)
    small = await thumbs.poster(path) if path else None
    if small:
        return FileResponse(small, media_type="image/jpeg", headers=THUMB_CACHE)
    return PlainTextResponse("not found", status_code=404)


# ----- Video tab: Create, Library, Schedule -----

def _presenter() -> dict:
    """The chosen presenter from the cached HeyGen list (no network call), for the Create page."""
    aid = db.get_setting("heygen_avatar_id") or ""
    cached = video._choices_cache.get("data")
    a = next((x for x in (cached[0] if cached else []) if x["id"] == aid), None)
    return {"id": aid, "name": (a or {}).get("name") or ("chosen" if aid else ""), "image": (a or {}).get("image") or ""}


@app.get("/videos/create", response_class=HTMLResponse)
async def video_create_page(request: Request):
    products = studio.products_for_picker()
    presenters: list = []
    if config.is_set("HEYGEN_API_KEY"):   # Indian-looking presenters, cheapest first (saved copy, no waiting)
        (looks, voices), _ = await _heygen_lists(wait=0.5)
        _check_faces()
        presenters = video.shortlist(looks, voices, db.get_setting("heygen_avatar_id") or "")[0]
    return render(request, "video_create.html", products=products, categories=studio.categories(products),
                  presenter=_presenter(), presenters=presenters, current_avatar=db.get_setting("heygen_avatar_id") or "",
                  max_words=video.MAX_WORDS, heygen=config.is_set("HEYGEN_API_KEY"), max_images=studio.MAX_IMAGES)


@app.post("/videos/details-draft")
async def video_create_details(name: str = Form(""), script: str = Form(""), product_ids: list[str] = Form([])):
    """Create page: the agent writes the YouTube title, description and hashtags for him to check and change."""
    ids = [p for p in dict.fromkeys(x.strip() for x in product_ids) if p][:10]
    if not name.strip() and not ids:
        return JSONResponse({"error": "Choose a product or type the name first"}, status_code=400)
    if not name.strip():
        with db.connect() as c:
            r = c.execute("SELECT name FROM products WHERE id=?", (ids[0],)).fetchone()
        name = r["name"] if r else ""
    meta = await ytmeta.write(" ".join(name.split())[:120], script.strip(), ids)
    return {"title": meta["title"], "description": meta["description"], "hashtags": ytmeta.hashtag_line(meta["tags"]),
            "count": len(meta["tags"])}


@app.post("/videos/create")
async def video_create(name: str = Form(""), price: str = Form(""), script: str = Form(""),
                       product_ids: list[str] = Form([]), images: list[UploadFile] = File([]), hold: str = Form(""),
                       avatar_id: str = Form(""), title: str = Form(""), description: str = Form(""),
                       hashtags: str = Form("")):
    if not name.strip():
        return back("/videos/create", "Type the product name")
    if not config.is_set("HEYGEN_API_KEY"):
        return back("/videos/create", "HeyGen key missing (Keys page)")
    if not script.strip() and not config.is_set("ANTHROPIC_API_KEY"):
        return back("/videos/create", "Type a script (the Claude key for writing one is missing)")
    uploads = []
    for f in images or []:
        if not f or not f.filename:
            continue
        data = await f.read(library.MAX_BYTES + 1)
        if data and len(data) <= library.MAX_BYTES:
            uploads.append(data)
    ids = [p for p in dict.fromkeys(x.strip() for x in product_ids) if p][:10]
    vid = studio.create(name, price, script, ids, uploads, hold == "1", avatar_id, title, description, hashtags)
    _spawn(studio.make(vid))
    return back(f"/videos/library#v{vid}", "Making the video. It takes 5 to 15 minutes and then shows here, ready to schedule.")


# ----- Videos > Non-AI Video: pictures, 3 lines each, brand strips and music; no Claude or HeyGen -----

@app.get("/videos/nonai", response_class=HTMLResponse)
async def video_nonai_page(request: Request):
    products = studio.products_for_picker()
    return render(request, "video_nonai.html", products=products, categories=studio.categories(products),
                  tracks=nonai.tracks(), per_choices=nonai.PER_CHOICES, default_per=nonai.DEFAULT_PER,
                  max_pictures=nonai.MAX_PICTURES, max_seconds=int(slideshow.MAX_SECONDS),
                  end_seconds=slideshow.END_SECONDS, min_per=slideshow.MIN_PER, line_max=nonai.LINE_MAX,
                  langs=lang.choices(), voice_ready=tts.ready(), voice_chars=tts.used_this_month(),
                  voice_free=tts.FREE_CHARS, default_track=nonai.DEFAULT_TRACK)


@app.post("/videos/nonai")
async def video_nonai_create(title: str = Form(""), description: str = Form(""), hashtags: str = Form(""),
                             music: str = Form(""), per: int = Form(nonai.DEFAULT_PER), plan: str = Form("[]"),
                             language: str = Form("en"), voice: str = Form(""),
                             images: list[UploadFile] = File([])):
    """Answers with JSON: the page sends it with fetch so pictures picked in several goes all arrive."""
    try:
        slides = json.loads(plan or "[]")
        if not isinstance(slides, list):
            raise ValueError
    except ValueError:
        return JSONResponse({"error": "Something went wrong with the picture list. Reload the page."}, status_code=400)
    uploads = []
    for f in images or []:
        data = await f.read(library.MAX_BYTES + 1) if f and f.filename else b""
        uploads.append(data if data and len(data) <= library.MAX_BYTES else b"")
    try:
        vid = nonai.create(title, description, hashtags, slides, uploads, music, per, language, bool(voice))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    _spawn(nonai.make(vid))
    return {"go": f"/videos/library?msg=Making+the+video.+It+takes+1+to+3+minutes.#v{vid}"}


# ----- Videos > Product image: a product card picture (Pillow on the server, no AI, no cost) -----

@app.get("/images/card", response_class=HTMLResponse)
async def card_page(request: Request, pid: str = ""):
    products = cardmaker.products()
    return render(request, "card_maker.html", products=products, categories=studio.categories(products),
                  formats=cardmaker.FORMATS, frames=cardmaker.FRAMES, pid=pid,
                  title_max=cardmaker.TITLE_MAX, sub_max=cardmaker.SUB_MAX)


async def _card_png(pid: str, title: str, details: str, fmt: str, frame: str, photo: UploadFile | None) -> bytes:
    data = await photo.read(library.MAX_BYTES + 1) if photo is not None and photo.filename else b""
    if len(data) > library.MAX_BYTES:
        data = b""
    if not data and pid:
        data = await cardmaker.product_photo(pid) or b""
    return await asyncio.to_thread(cardmaker.render, title, details, data or None, fmt, frame)


@app.post("/images/card/render")
async def card_render(pid: str = Form(""), title: str = Form(""), details: str = Form(""), fmt: str = Form("portrait"),
                      frame: str = Form("teal"), photo: UploadFile | None = File(None)):
    png = await _card_png(pid, title, details, fmt, frame, photo)
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/images/card/save")
async def card_save(pid: str = Form(""), title: str = Form(""), details: str = Form(""), fmt: str = Form("portrait"),
                    frame: str = Form("teal"), photo: UploadFile | None = File(None)):
    """Keep the card in the product's knowledge-base files, so the WhatsApp agent can send it and videos can use it."""
    with db.connect() as c:
        p = c.execute("SELECT id, name FROM products WHERE id=?", (pid,)).fetchone()
    if not p:
        return JSONResponse({"error": "Pick a product first, so the picture can be kept with it."}, status_code=400)
    png = await _card_png(pid, title, details, fmt, frame, photo)
    label = f"Product card ({cardmaker.FORMATS.get(fmt, cardmaker.FORMATS['portrait'])[0].split(' (')[0]})"
    fid = library.add_file(pid, cardmaker.file_name(title or p["name"]), png, label)
    db.log("kb", f"Product card saved to {p['name']}")
    return {"ok": True, "file": f"/kb/files/{fid}", "product": f"/kb/products/{pid}#files"}


@app.get("/videos/music/{key}")
async def video_music(key: str):
    path = nonai.track_path(key)
    if not path or not path.exists():
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@app.post("/videos/music/{key}")
async def video_music_replace(key: str, file: UploadFile = File(None)):
    try:
        data = await file.read(nonai.MUSIC_MAX_BYTES + 1) if file and file.filename else b""
        nonai.replace_track(key, file.filename if file else "", data)
    except ValueError as e:
        return back("/videos/nonai#music", str(e))
    return back("/videos/nonai#music", "Track replaced with your file. New videos use it.")


@app.post("/videos/music/{key}/reset")
async def video_music_reset(key: str):
    nonai.reset_track(key)
    return back("/videos/nonai#music", "Built-in track back")


@app.get("/videos/{vid}/progress")
async def video_progress(vid: int):
    v = video.get(vid)
    if not v:
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"status": v["status"], "percent": nonai.progress(vid) if v["status"] == "making" else 100,
            "waiting": nonai.queue_position(vid)}


@app.get("/videos/library", response_class=HTMLResponse)
async def video_library(request: Request, kind: str = ""):
    return render(request, "video_library.html", lib=studio.library_rows(kind), status_words=VIDEO_STATUS,
                  kind_of=studio.video_kind, auto_waiting=autovideo.waiting_ids())


# ----- Videos > Auto Non-AI (autovideo.py): planned daily picture Shorts, posted only after Approve -----

@app.get("/videos/auto", response_class=HTMLResponse)
async def video_auto_page(request: Request):
    return render(request, "video_auto.html", auto=await asyncio.to_thread(autovideo.view),
                  tracks=nonai.tracks(), results=await asyncio.to_thread(ytstats.report))


@app.post("/videos/auto/results/refresh")
async def video_auto_results_refresh():
    if not config.is_set("YOUTUBE_REFRESH_TOKEN"):
        return back("/videos/auto#results", "Connect YouTube on the Schedule page first")
    try:
        note = await ytstats.refresh()
    except Exception as e:
        return back("/videos/auto#results", f"Could not read YouTube numbers: {e}")
    return back("/videos/auto#results", "YouTube numbers updated." + (f" {note}" if note else ""))


@app.post("/videos/auto/suggestion")
async def video_auto_suggestion(key: str = Form(...), action: str = Form("accept")):
    if action == "dismiss":
        ytstats.dismiss(key)
        return back("/videos/auto#results", "Dismissed. It won't be suggested again.")
    try:
        msg = await asyncio.to_thread(ytstats.accept, key)
    except ValueError as e:
        return back("/videos/auto#results", str(e))
    return back("/videos/auto#results", msg)


@app.post("/videos/auto/run")
async def video_auto_run(kind: str = Form(""), lang: str = Form(""), post: str = Form("post")):
    try:
        autovideo.run_now(kind, lang, post != "save")   # in the loop: it starts the maker task
    except ValueError as e:
        return back("/videos/auto", str(e))
    if post == "save":
        after = "It lands in the Library and waits for your Approve."
    elif autovideo.auto_posting():
        after = "It lands in the Library and goes on the YouTube schedule at its time by itself."
    else:
        after = "It lands in the Library and waits for your Approve (Approve first is on)."
    return back("/videos/auto#history", f"Making the video now (1 to 3 minutes). {after}")


def _auto_back(back_to: str) -> str:
    """Auto video forms sit on the Auto Non-AI tab and on the Schedule page: go back to the one used."""
    return back_to if back_to.startswith(("/videos/auto", "/videos/schedule")) else "/videos/auto"


@app.post("/videos/auto/settings")
async def video_auto_settings(on: str = Form(""), slots: str = Form(""), kinds: list[str] = Form([]),
                              make_time: str = Form("07:00"), cooldown: int = Form(5), max_waiting: int = Form(8),
                              langs: list[str] = Form([]), regional: list[str] = Form([]),
                              back_to: str = Form("/videos/auto#settings")):
    to = _auto_back(back_to)
    try:
        autovideo.save_settings(bool(on), slots, kinds, make_time, cooldown, max_waiting,
                                langs or None, regional or None)
    except ValueError as e:
        return back(to, str(e))
    return back(to.split("#")[0] + "#plan", "Saved. The plan follows the new settings.")


@app.post("/videos/auto/posting")
async def video_auto_posting(mode: str = Form("auto"), paused: str = Form(""), daily_cap: int = Form(4),
                             premium_words: str = Form("premium"), back_to: str = Form("/videos/auto#posting")):
    autovideo.save_posting(mode != "approve", bool(paused), daily_cap, premium_words)
    if paused:
        msg = "Paused. Nothing is made or posted by itself until you un-pause."
    elif mode == "approve":
        msg = "Saved. Each auto video now waits for your Approve."
    else:
        msg = f"Saved. Auto videos go on the YouTube schedule by themselves, at most {autovideo.daily_cap()} a day."
    return back(_auto_back(back_to), msg)


@app.post("/videos/auto/clean")
async def video_auto_clean(back_to: str = Form("/videos/auto")):
    n = await asyncio.to_thread(autovideo.clean_and_replan)
    return back(_auto_back(back_to), f"Cleaned: {n['posts']} scheduled auto post(s) cancelled, {n['videos']} made "
                                     "video(s) removed, plan made again. Today's and tomorrow's videos are made in "
                                     "the next minutes. Nothing already on YouTube was touched.")


@app.post("/videos/auto/{pid}/change")
async def video_auto_change(pid: int, kind: str = Form(...), lang: str = Form(...),
                            back_to: str = Form("/videos/auto")):
    to = _auto_back(back_to)
    try:
        await asyncio.to_thread(autovideo.change, pid, kind, lang)
    except ValueError as e:
        return back(to, str(e))
    return back(to, "Changed. The video is made with this type and language.")


@app.post("/videos/auto/{pid}/skip")
async def video_auto_skip(pid: int):
    autovideo.skip(pid)
    return back("/videos/auto", "Skipped. That slot gets no video; the plan still runs to the end of tomorrow.")


@app.post("/videos/auto/{pid}/replan")
async def video_auto_replan(pid: int):
    try:
        autovideo.replan(pid)
    except ValueError as e:
        return back("/videos/auto", str(e))
    return back(f"/videos/auto#p{pid}", "Other products chosen for this video")


@app.post("/videos/auto/approve-all")
async def video_auto_approve_all():
    n = autovideo.approve_all()
    return back("/videos/auto#history", f"Approved {n} video(s). They post on YouTube at their times (IST)."
                if n else "Nothing is waiting for your OK")


@app.post("/videos/{vid}/approve")
async def video_approve(vid: int, back_to: str = Form("/videos/library")):
    try:
        at = autovideo.approve(vid)
    except ValueError as e:
        return back(back_to, str(e))
    return back(back_to if back_to.startswith("/videos/") else "/videos/library",
                f"Approved. Posts on YouTube {at.astimezone(config.TZ):%d %b %H:%M} IST.")


@app.get("/videos/{vid}/file.mp4")
async def video_file(vid: int):
    path = video.library_file(vid)
    if path:
        return FileResponse(path, media_type="video/mp4")
    v = video.get(vid)
    if v and v["video_url"]:
        return RedirectResponse(v["video_url"], status_code=302)
    return PlainTextResponse("not found", status_code=404)


@app.post("/videos/{vid}/retry")
async def video_retry(vid: int):
    v = video.get(vid)
    if not v or (v["source"] or "") not in ("custom", nonai.SOURCE) or v["status"] != "failed":
        return back("/videos/library", "This video can't be made again")
    video.update(vid, status="making", error="", progress="0")
    _spawn(nonai.make(vid) if v["source"] == nonai.SOURCE else studio.make(vid))
    return back(f"/videos/library#v{vid}", "Trying again")


@app.post("/videos/{vid}/remove")
async def video_remove(vid: int):
    if video.get(vid):
        studio.remove(vid)
    return back("/videos/library", "Video removed from the Library")


@app.get("/videos/schedule", response_class=HTMLResponse)
async def video_schedule_page(request: Request, v: int = 0):
    from datetime import timedelta
    lib = studio.library_rows()
    ready = [x for x in lib["done"] if x["status"] in ("ready", "published")]
    ctx = await _youtube_context()
    ig, ig_err = await _fast("instagram_account", instagram.account, 600, {}) if instagram.connected() else ({}, "")
    soon = (datetime.now(config.TZ) + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return render(request, "video_schedule.html", ready=ready, pick=v, yt_posts=studio.posts("youtube"),
                  ig_posts=studio.posts("instagram"), ig=ig, ig_err=ig_err, ig_set=instagram.connected(), default_when=soon.strftime("%Y-%m-%dT%H:%M"),
                  auto=await asyncio.to_thread(autovideo.view), **ctx)


@app.post("/videos/schedule")
async def video_schedule_add(video_id: int = Form(0), platform: str = Form(...), when: str = Form("")):
    try:
        studio.add_post(video_id, platform, when)
    except ValueError as e:
        return back(f"/videos/schedule#{platform}", str(e) or "Check the time")
    if platform == "youtube":
        msg = "Scheduled on YouTube."
    elif instagram.connected():
        msg = "Scheduled on Instagram."
    else:
        msg = "Saved on the Instagram schedule. Nothing is posted until Instagram is connected on the Keys page."
    return back(f"/videos/schedule#{platform}", msg)


@app.post("/videos/instagram/mirror")
async def video_instagram_mirror(on: str = Form("")):
    db.set_setting("instagram_mirror", bool(on))
    return back("/videos/schedule#instagram", "Saved. New YouTube videos also go on Instagram." if on else
                "Saved. Only videos you schedule here go on Instagram.")


@app.post("/videos/schedule/{pid}/cancel")
async def video_schedule_cancel(pid: int):
    studio.cancel_post(pid)
    return back("/videos/schedule", "Cancelled")


@app.get("/videos/setup", response_class=HTMLResponse)
async def video_setup(request: Request, refresh: str = ""):
    if refresh:
        await _heygen_lists(force=True)
        return back("/videos/setup", "Reloading the lists from HeyGen in the background. Refresh this page in a minute or two.")
    (avatars, voices), err = await _heygen_lists()
    checking = _check_faces()
    avatars, voices = video.shortlist(avatars, voices, db.get_setting("heygen_avatar_id") or "",
                                      db.get_setting("heygen_voice_id") or "")
    making = bool(_running.get("new_presenter") and not _running["new_presenter"].done())
    return render(request, "video_setup.html", avatars=avatars, voices=voices, err=err, engine_names=video.ENGINE_NAMES,
                  reloading=bool(_running.get("heygen_choices") and not _running["heygen_choices"].done()),
                  checking=checking, making=making, new_prompt=video.NEW_PRESENTER_PROMPT,
                  new_error=_last_error.get("new_presenter", ""))


@app.post("/videos/presenter/new")
async def video_presenter_new(description: str = Form(""), photo: UploadFile | None = File(None),
                              voice: UploadFile | None = File(None), agree: str = Form(""), only_voice: str = Form("")):
    if not config.is_set("HEYGEN_API_KEY"):
        return back("/videos/setup", "HeyGen key missing (Keys page)")
    if _running.get("new_presenter") and not _running["new_presenter"].done():
        return back("/videos/setup#new-presenter", "A presenter is already being made. Refresh in a few minutes.")
    data = None
    if photo is not None and photo.filename:
        if agree != "1":
            return back("/videos/setup#new-presenter", "Tick the box to confirm the person in the photo agreed")
        data = await photo.read(library.MAX_BYTES + 1)
        if not data or len(data) > library.MAX_BYTES:
            return back("/videos/setup#new-presenter", "That photo is empty or too big")
    sound = None
    if voice is not None and voice.filename:
        if agree != "1":
            return back("/videos/setup#new-presenter", "Tick the box to confirm the person in the recording agreed")
        sound = await voice.read(library.MAX_BYTES + 1)
        if not sound or len(sound) > library.MAX_BYTES:
            return back("/videos/setup#new-presenter", "That recording is empty or too big (20 MB at most)")
    if only_voice:
        if not sound:
            return back("/videos/setup#new-presenter", "Choose a voice recording first")
        _refresh("new_presenter", lambda: video.make_presenter("", None, voice=sound))
        db.log("video", "Asked HeyGen for our own voice")
        return back("/videos/setup#new-presenter", "HeyGen is making our own voice (no fee to make it). It takes "
                    "a minute; it is then chosen for new videos and shows first in the voice list.")
    _refresh("new_presenter", lambda: video.make_presenter(description, data, voice=sound))
    db.log("video", "Asked HeyGen for our own Indian presenter (" + ("from a photo" if data else "from a description")
           + (" with our own voice" if sound else "") + ")")
    return back("/videos/setup#new-presenter", "HeyGen is making the presenter (about $1.32 once)"
                + (" and our own voice" if sound else "") + ". It takes a few minutes; it is then chosen for new "
                "videos and shows first in the list.")


@app.post("/videos/setup")
async def video_setup_save(heygen_avatar_id: str = Form(""), heygen_voice_id: str = Form(""),
                           video_daily: str = Form("0"), video_time: str = Form("10:00"),
                           video_mode: str = Form("approval"), video_language: str = Form(...),
                           video_background: str = Form("#0f766e"), youtube_privacy: str = Form("public"),
                           heygen_engine: str = Form("avatar_iii"), video_ad_style: str = Form("0"),
                           ad_phone: str = Form("93155 45821"), ad_website: str = Form("www.arambhika.com")):
    values = {"heygen_engine": heygen_engine if heygen_engine in ("avatar_iii", "avatar_iv", "auto") else "avatar_iii",
              "heygen_avatar_id": heygen_avatar_id.strip(), "heygen_voice_id": heygen_voice_id.strip(),
              "video_daily": video_daily == "1", "video_time": video_time if len(video_time) == 5 else "10:00",
              "video_mode": "auto" if video_mode == "auto" else "approval", "video_language": video_language.strip(),
              "video_background": video_background, "video_ad_style": video_ad_style == "1",
              "ad_phone": " ".join(ad_phone.split())[:20] or "93155 45821",
              "ad_website": ad_website.strip()[:40] or "www.arambhika.com", "youtube_privacy": youtube_privacy
              if youtube_privacy in ("public", "unlisted", "private") else "public"}
    for k, v in values.items():
        db.set_setting(k, v)
    db.log("video", f"Video settings saved: daily={values['video_daily']} at {values['video_time']}, mode={values['video_mode']}")
    return back("/videos/setup", "Video settings saved")


# ----- YouTube: approvals, schedule, posted videos, stats, comments -----

async def _safe(coro, default):
    try:
        return await asyncio.wait_for(coro, 12), ""
    except Exception as e:
        return default, str(e) or type(e).__name__


@app.get("/youtube")
async def youtube_page(v: str = ""):
    if v:
        return RedirectResponse(f"/youtube/comments?v={v}", status_code=303)
    return RedirectResponse("/videos/library", status_code=303)


async def _youtube_context() -> dict:
    """Channel stats, HeyGen balance, connect steps and posted videos, shown on the Schedule page."""
    with db.connect() as c:
        rows = c.execute("SELECT * FROM videos WHERE youtube_id!='' ORDER BY id DESC LIMIT 30").fetchall()
        working = c.execute("SELECT * FROM videos WHERE status IN ('script_ready','rendering','ready','uploading') "
                            "ORDER BY id DESC").fetchall()
        dropped = c.execute("SELECT * FROM videos WHERE status IN ('failed','rejected') ORDER BY id DESC LIMIT 20").fetchall()
        today_done = c.execute("SELECT 1 FROM videos WHERE day=?", (datetime.now(config.TZ).date().isoformat(),)).fetchone()
    checks = []
    if config.is_set("YOUTUBE_REFRESH_TOKEN"):
        checks.append(_fast("youtube_status", youtube.status, 600, {}))
    if config.is_set("HEYGEN_API_KEY"):
        checks.append(_fast("heygen_quota", video.quota, 600, {}))
    results = await asyncio.gather(*checks)
    yt, yt_err = results.pop(0) if config.is_set("YOUTUBE_REFRESH_TOKEN") else ({}, "")
    hg, hg_err = results.pop(0) if config.is_set("HEYGEN_API_KEY") else ({}, "")
    writing = db.get_setting("video_writing_since") or ""
    if writing and (db.now() - datetime.fromisoformat(writing)).total_seconds() > 600:
        writing = ""
    totals = {"views": 0, "likes": 0, "comments": 0}
    for r in rows:
        st = json.loads(r["stats"] or "{}")
        totals["views"] += int(st.get("viewCount", 0) or 0)
        totals["likes"] += int(st.get("likeCount", 0) or 0)
        totals["comments"] += int(st.get("commentCount", 0) or 0)
    return dict(rows=rows, working=working, dropped=dropped,
                schedule=upcoming_scripts(bool(today_done)), status_words=VIDEO_STATUS, yt=yt, yt_err=yt_err,
                yt_set=config.is_set("YOUTUBE_REFRESH_TOKEN"), yt_client=config.is_set("YOUTUBE_CLIENT_ID"),
                hg=hg, hg_err=hg_err, heygen=config.is_set("HEYGEN_API_KEY"), writing=writing, totals=totals,
                connect_url=youtube.auth_url() if config.is_set("YOUTUBE_CLIENT_ID") else "")


VIDEO_STATUS = {"making": "Being made", "script_ready": "Script waiting for your OK", "rendering": "HeyGen is making the video",
                "ready": "Ready", "uploading": "Uploading to YouTube", "published": "Posted",
                "failed": "Failed", "rejected": "Rejected"}


def upcoming_scripts(today_done: bool, days: int = 5) -> list[str]:
    """When the next daily scripts will be written (India time), as readable labels."""
    s = db.all_settings()
    if not s["video_daily"]:
        return []
    from datetime import timedelta
    now = datetime.now(config.TZ)
    hh, mm = (int(x) for x in s["video_time"].split(":"))
    first = now.date() + timedelta(days=1 if today_done else 0)
    out = []
    for i in range(days):
        d = first + timedelta(days=i)
        when = datetime(d.year, d.month, d.day, hh, mm, tzinfo=config.TZ)
        if d == now.date():
            out.append("Today, any minute now" if when <= now else f"Today {when:%H:%M}")
        elif d == now.date() + timedelta(days=1):
            out.append(f"Tomorrow {when:%H:%M}")
        else:
            out.append(f"{when:%a %d %b %H:%M}")
    return out


@app.post("/youtube/connect")
async def youtube_connect(code: str = Form(...)):
    try:
        await youtube.exchange_code(code)
        st = await youtube.status(force=True)
        _fast_cache["youtube_status"] = (time.time(), st)
    except Exception as e:
        db.log("error", f"YouTube connect failed: {e}")
        return back("/videos/schedule", f"YouTube connect failed: {e}")
    name = st.get("channel", {}).get("title") or "YouTube"
    db.log("security", f"YouTube connected to {name}" + (f" ({'; '.join(st['problems'])})" if st["problems"] else ""))
    return back("/videos/schedule", f"Connected to {name}." + (" " + " ".join(st["problems"]) if st["problems"] else ""))


@app.post("/youtube/check")
async def youtube_check():
    youtube.forget_cache()
    _fast_cache.pop("youtube_status", None)
    _fast_cache.pop("heygen_quota", None)
    return back("/videos/schedule", "Checked again")


@app.post("/youtube/stats")
async def youtube_stats():
    try:
        await video.refresh_stats()
        youtube.forget_cache()
        return back("/videos/schedule", "Views updated")
    except Exception as e:
        return back("/videos/schedule", f"Could not get views: {e}")


@app.get("/youtube/comments", response_class=HTMLResponse)
async def youtube_comments(request: Request, v: str = "", refresh: str = ""):
    st, err = await _fast("youtube_status", youtube.status, 600, {})
    comments = []
    if st.get("channel"):
        comments, err = await _safe(youtube.channel_comments(st["channel"]["id"], force=bool(refresh)), [])
    elif not err:
        err = " ".join(st.get("problems") or ["YouTube is not connected yet."])
    if v:
        comments = [c for c in comments if c["video_id"] == v]
    with db.connect() as c:
        titles = {r["youtube_id"]: r["title"] for r in c.execute("SELECT youtube_id, title FROM videos WHERE youtube_id!=''")}
    drafts = db.get_setting("comment_drafts") or {}
    return render(request, "youtube_comments.html", comments=comments, err=err, current=v, titles=titles,
                  drafts=drafts, can_reply=st.get("can_reply", False))


@app.post("/youtube/draft")
async def youtube_draft(v: str = Form(""), cid: str = Form(...), comment: str = Form(...)):
    try:
        draft = await jobs.comment_reply(comment)
    except Exception as e:
        return back(f"/youtube/comments?v={v}#c{cid}", f"Could not draft: {e}")
    drafts = db.get_setting("comment_drafts") or {}
    drafts[cid] = draft
    db.set_setting("comment_drafts", dict(list(drafts.items())[-100:]))
    return back(f"/youtube/comments?v={v}#c{cid}", "Draft ready. Edit it if needed, then press Post reply.")


@app.post("/youtube/reply")
async def youtube_reply(v: str = Form(""), cid: str = Form(...), text: str = Form("")):
    if not text.strip():
        return back(f"/youtube/comments?v={v}#c{cid}", "Type a reply first, or press Draft a reply")
    try:
        await youtube.reply(cid, text.strip())
    except Exception as e:
        return back(f"/youtube/comments?v={v}#c{cid}", f"Reply failed: {e}")
    db.log("video", f"Replied to YouTube comment {cid}: {text[:100]}")
    drafts = db.get_setting("comment_drafts") or {}
    drafts.pop(cid, None)
    db.set_setting("comment_drafts", drafts)
    youtube.forget_cache()
    return back(f"/youtube/comments?v={v}", "Reply posted")


# ----- activity -----

@app.get("/activity", response_class=HTMLResponse)
async def activity(request: Request, kind: str = ""):
    problems = ("error", "security", "guard")
    with db.connect() as c:
        if kind == "problems":
            rows = c.execute("SELECT * FROM activity WHERE kind IN (?,?,?) ORDER BY id DESC LIMIT 300", problems).fetchall()
        else:
            rows = c.execute("SELECT * FROM activity WHERE kind LIKE ? ORDER BY id DESC LIMIT 300", (f"%{kind}%",)).fetchall()
        health = {
            "last_in": c.execute("SELECT MAX(created_at) FROM messages WHERE direction='in'").fetchone()[0],
            "last_sent": c.execute("SELECT MAX(created_at) FROM messages WHERE direction='out' AND status='sent'").fetchone()[0],
            "last_error": c.execute("SELECT ts, text FROM activity WHERE kind IN (?,?,?) ORDER BY id DESC LIMIT 1",
                                    problems).fetchone(),
            "webhook": db.get_setting("webhook_check") or {},
            "hook": db.get_setting("last_webhook") or {},
        }
    return render(request, "activity.html", rows=rows, kind=kind, health=health)


# ----- costs -----

@app.get("/costs", response_class=HTMLResponse)
async def costs_page(request: Request):
    """Only local numbers, so it opens at once. The HeyGen balance is the last saved copy (refreshed in the background)."""
    hg = None
    if config.is_set("HEYGEN_API_KEY"):
        hg, _ = await _fast("heygen_quota", video.quota, 600, {}, wait=0.5)
    return render(request, "costs.html", s=costs.summary(), days=costs.daily(), videos=costs.recent_videos(),
                  heygen=hg or {}, budget=float(db.get_setting("claude_monthly_budget_usd") or 0),
                  droplet_monthly=costs.setting("droplet_monthly_usd"), inr=costs.setting("usd_to_inr"),
                  wa_free=costs.WA_FREE_PER_MONTH, wa_inr=costs.WA_INR_PER_MESSAGE)


@app.post("/costs")
async def costs_save(droplet_monthly_usd: float = Form(12), usd_to_inr: float = Form(90)):
    db.set_setting("droplet_monthly_usd", max(0.0, droplet_monthly_usd))
    db.set_setting("usd_to_inr", usd_to_inr if usd_to_inr > 0 else 90.0)
    return back("/costs", "Saved")


# ----- architecture -----

@app.get("/architecture", response_class=HTMLResponse)
async def architecture_page(request: Request):
    """What is connected to what, and whose account each part uses. Fixed text, no keys."""
    return render(request, "architecture.html")


# ----- settings -----

@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    return render(request, "settings.html", owner_phone=auth.owner_phone())


@app.post("/settings")
async def settings_save(audience: str = Form(...), allowlist: str = Form(""),
                        max_replies_per_number_per_day: int = Form(...), max_sends_per_day: int = Form(...),
                        hot_lead_score: int = Form(...), reply_model: str = Form(...), reply_effort: str = Form(...),
                        store_product_url: str = Form(...), claude_monthly_budget_usd: float = Form(30),
                        learn_daily: str = Form("1"), learn_time: str = Form("21:00"),
                        owner_phone: str | None = Form(None)):
    numbers = [guard.normalize_phone(x) for x in allowlist.replace(",", "\n").splitlines() if x.strip()]
    values = {
        "audience": audience if audience in ("allowlist", "everyone") else "allowlist",
        "allowlist": numbers,
        "max_replies_per_number_per_day": max(0, max_replies_per_number_per_day),
        "max_sends_per_day": max(0, max_sends_per_day),
        "hot_lead_score": min(100, max(1, hot_lead_score)),
        "reply_model": reply_model.strip(),
        "reply_effort": reply_effort if reply_effort in ("low", "medium", "high") else "low",
        "store_product_url": store_product_url.strip(),
        "claude_monthly_budget_usd": max(0.0, claude_monthly_budget_usd),
        "learn_daily": learn_daily == "1",
        "learn_time": learn_time if len(learn_time) == 5 else "21:00",
    }
    if owner_phone is not None:
        values["owner_phone"] = guard.normalize_phone(owner_phone)
    for k, v in values.items():
        db.set_setting(k, v)
    db.log("system", f"Settings saved: audience={values['audience']}, {len(numbers)} test numbers")
    return back("/settings", "Settings saved")


@app.post("/settings/password")
async def change_password(request: Request, current: str = Form(...), password: str = Form(...), password2: str = Form(...)):
    if not auth.check_secret(current, db.get_setting("password_hash")):
        return back("/settings", "Current password is wrong")
    if len(password) < 10 or password != password2:
        return back("/settings", "New password must be 10+ characters and match")
    db.set_setting("password_hash", auth.hash_secret(password))
    resp = back("/settings", "Password changed")
    resp.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.MAX_AGE, httponly=True,
                    secure=request.url.scheme == "https", samesite="lax")
    return resp


@app.post("/settings/login")
async def set_login_required(request: Request, on: str = Form(...), password: str = Form(""), password2: str = Form("")):
    """Turn the dashboard password on or off. Turning it on needs a password if none is saved yet."""
    if on != "1":
        db.set_setting("login_required", False)
        db.log("security", f"Dashboard password turned OFF from {request.client.host if request.client else '?'}: anyone with the link can open it")
        return back("/settings", "Password is off. The dashboard opens without a password.")
    if password or not db.get_setting("password_hash"):
        if len(password) < 10 or password != password2:
            return back("/settings", "Password must be 10+ characters and match")
        db.set_setting("password_hash", auth.hash_secret(password))
    db.set_setting("login_required", True)
    db.log("security", "Dashboard password turned ON")
    resp = back("/settings", "Password is on. You stay logged in on this device.")
    resp.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.MAX_AGE, httponly=True,
                    secure=request.url.scheme == "https", samesite="lax")
    return resp


# ----- keys -----

@app.get("/keys", response_class=HTMLResponse)
async def keys_page(request: Request):
    return render(request, "keys.html", keys=[(n, l, h, config.is_set(n)) for n, l, h in config.KEYS],
                  webhook_url=_domain_webhook_url() or public_webhook_url(request),
                  verify_token=config.get("WA_VERIFY_TOKEN"))


@app.post("/keys")
async def keys_save(request: Request):
    form = await request.form()
    updates = {}
    for name, _, _ in config.KEYS:
        v = str(form.get(name, "")).strip()
        if v:
            updates[name] = v
        if form.get(f"clear_{name}"):
            updates[name] = ""
    if updates:
        config.set_values(updates)
        if "INSTAGRAM_ACCESS_TOKEN" in updates:
            instagram.forget_cache()
            _fast_cache.pop("instagram_account", None)
        db.log("security", "Keys updated: " + ", ".join(sorted(updates)))
    return back("/keys", f"Saved {len(updates)} key(s)" if updates else "Nothing changed")


@app.post("/keys/zoho-code")
async def keys_zoho_code(code: str = Form(...)):
    ok, info = await zoho.exchange_grant_code(code)
    db.log("security", f"Zoho connect: {info}")
    if ok:
        _spawn(zoho.sync_products())
    return back("/keys", info + (". Products are syncing now." if ok else ""))


@app.post("/keys/test/{what}")
async def keys_test(what: str):
    try:
        if what == "claude":
            r = await brain.draft_reply(None, "Hi, do you sell nickel strip?")
            return back("/keys", f"Claude works. Sample reply: {r['reply'][:150]}")
        if what == "zoho":
            n = await zoho.sync_products()
            return back("/keys", f"Zoho works. {n} products synced.")
        if what == "instagram":
            acc = await instagram.account(force=True)
            _fast_cache.pop("instagram_account", None)
            return back("/keys", f"Instagram works. Reels will go to @{acc.get('username', '')}.")
    except Exception as e:
        return back("/keys", f"Test failed: {e}")
    return back("/keys")


# ----- learning: teach, questions, suggestions -----

def _question_before(mid: int, phone: str) -> str:
    """The customer's messages that this agent reply answered."""
    with db.connect() as c:
        rows = c.execute("SELECT direction, body FROM messages WHERE phone=? AND id<? ORDER BY id DESC LIMIT 20",
                         (phone, mid)).fetchall()
    found: list[str] = []
    for r in rows:
        if r["direction"] == "in":
            found.append(r["body"])
        elif found:
            break
    return " / ".join(reversed(found[:3]))[:300] or "Customer question"


@app.post("/messages/{mid}/teach")
async def teach(mid: int, answer: str = Form(...), send: str = Form("0"), title: str = Form("")):
    m = db.get_message(mid)
    if not m:
        return back("/chats", "Message not found")
    question = title.strip() or _question_before(mid, m["phone"])
    tools.learn(question, answer, f"taught in chat {m['phone'][-4:]}")
    msg = "Learned. The agent will use this from the next reply."
    if send == "1":
        ok, info = await replies.send_manual(m["phone"], answer.strip())
        msg += " Sent to the customer too." if ok else f" Not sent: {info}"
    return back(f"/chats/{m['phone']}#m{mid}", msg)


@app.post("/chats/{phone}/send-file")
async def chat_send_file(phone: str, file_id: int = Form(...), caption: str = Form("")):
    ok, info = await replies.send_file(phone, file_id, caption.strip(), manual=True)
    return back(f"/chats/{phone}", "File sent" if ok else f"Not sent: {info}")


@app.get("/questions", response_class=HTMLResponse)
async def questions_page(request: Request):
    with db.connect() as c:
        open_q = c.execute("SELECT q.*, c.name FROM questions q LEFT JOIN contacts c ON c.phone=q.phone "
                           "WHERE q.status='open' ORDER BY q.id DESC").fetchall()
        done_q = c.execute("SELECT * FROM questions WHERE status!='open' ORDER BY id DESC LIMIT 20").fetchall()
        sugg = c.execute("SELECT * FROM kb WHERE active=0 AND source LIKE 'suggested%' ORDER BY id DESC").fetchall()
        taught = c.execute("SELECT * FROM kb WHERE active=1 AND source!='' ORDER BY updated_at DESC LIMIT 15").fetchall()
    return render(request, "questions.html", open_q=open_q, done_q=done_q, sugg=sugg, taught=taught,
                  spend=core.month_spend(), by_task=core.spend_by_task())


@app.post("/questions/add")
async def question_add(question: str = Form(...), answer: str = Form(...)):
    """Saurabh adds a question and its answer by hand; the agent uses it from the next reply."""
    if not question.strip() or not answer.strip():
        return back("/questions", "Please fill both the question and the answer")
    tools.learn(question, answer, "added by Saurabh")
    return back("/questions", "Saved. The agent will use this from the next reply.")


@app.post("/questions/{qid}/answer")
async def question_answer(qid: int, answer: str = Form(...), send: str = Form("0"), save: str = Form("1")):
    with db.connect() as c:
        q = c.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    if not q:
        return back("/questions", "Question not found")
    answer = answer.strip()
    notes = []
    if save == "1":
        tools.learn(q["question"], answer, "answered question")
        notes.append("saved to knowledge")
    if send == "1" and q["phone"]:
        ok, info = await replies.send_manual(q["phone"], answer)
        notes.append("sent to customer" if ok else f"not sent: {info}")
    with db.connect() as c:
        c.execute("UPDATE questions SET status='answered', answer=?, answered_at=? WHERE id=?", (answer, db.iso(), qid))
    return back("/questions", "Answered: " + ", ".join(notes) if notes else "Answered")


@app.post("/questions/{qid}/dismiss")
async def question_dismiss(qid: int):
    with db.connect() as c:
        c.execute("UPDATE questions SET status='dismissed', answered_at=? WHERE id=?", (db.iso(), qid))
    return back("/questions", "Dismissed")


@app.post("/kb/{kid}/approve")
async def kb_approve(kid: int, title: str = Form(...), body: str = Form(...)):
    with db.connect() as c:
        c.execute("UPDATE kb SET title=?, body=?, active=1, source='approved suggestion', updated_at=? WHERE id=?",
                  (title.strip(), body.strip(), db.iso(), kid))
    db.log("kb", f"Approved suggestion: {title[:80]}")
    return back("/questions#suggestions", "Approved. The agent uses it from now on.")


@app.post("/learn/run")
async def learn_run():
    try:
        info = await jobs.nightly_review()
    except Exception as e:
        info = f"failed: {e}"
    return back("/questions#suggestions", f"Learning review: {info}")


@app.post("/whatsapp/check")
async def whatsapp_check(request: Request):
    db.set_setting("public_webhook_url", public_webhook_url(request))
    try:
        result = await check_webhook()
    except Exception as e:
        result = f"could not check: {e}"
        db.set_setting("webhook_check", {"ok": False, "at": db.iso(), "text": result})
    return back("/activity", f"WhatsApp check: {result}")


@app.get("/favicon.ico")
async def favicon():
    return Response(status_code=204)
