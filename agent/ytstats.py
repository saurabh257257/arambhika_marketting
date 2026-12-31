"""What gets views: daily YouTube numbers for every auto video, averaged by what the video was like.

Saurabh (21 Dec 2026): "add same feature so that views can be increase", and asked if it uses AI. It doesn't:
every morning the views, likes and comments (YouTube Data API) and the average watch time (YouTube Analytics
API) of each posted auto video are saved with its tags: type, language, premium, post time, opening and music.
After a few days the report averages them per tag. Suggestions are plain counting rules (a choice that gets
clearly more views than the rest); nothing changes until he presses Accept. No Claude calls, no cost.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config, db, lang, looks, nonai, youtube

log = logging.getLogger("agent.ytstats")

SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_stats (
    video_id INTEGER PRIMARY KEY,
    youtube_id TEXT NOT NULL,
    posted_at TEXT NOT NULL,       -- UTC ISO, when it went on YouTube
    views INTEGER DEFAULT 0,
    likes INTEGER DEFAULT 0,
    comments INTEGER DEFAULT 0,
    avg_view_s REAL,               -- average seconds watched (Analytics; empty until YouTube is reconnected)
    avg_view_pct REAL,             -- average percent of the video watched
    updated_at TEXT NOT NULL
);
"""
MIN_AGE_DAYS = 2        # a video is compared once it has been up this long
MIN_VIDEOS = 3          # a choice needs at least this many videos before it counts
BETTER = 1.25           # a suggestion needs 25% more views than the average of the others
KEEP_DAYS = 60          # numbers are refreshed for videos up to this old

DIMENSIONS = [   # (key, heading)
    ("lang", "Language"),
    ("kind", "Video type"),
    ("slot", "Post time (IST)"),
    ("opening", "Opening (first 2 s)"),
    ("look", "Design"),
    ("music", "Music"),
    ("premium", "Premium product in it"),
]


def init() -> None:
    with db.connect() as c:
        c.executescript(SCHEMA)


# ---------- collect ----------

def _posted_auto() -> list[dict]:
    """Auto videos on YouTube in the last KEEP_DAYS days, with when they went up."""
    since = db.iso(db.now() - timedelta(days=KEEP_DAYS))
    with db.connect() as c:
        rows = c.execute(
            "SELECT a.video_id, v.youtube_id, MAX(p.post_at) AS posted_at FROM auto_plan a "
            "JOIN videos v ON v.id=a.video_id JOIN video_posts p ON p.video_id=a.video_id "
            "WHERE v.youtube_id!='' AND p.platform='youtube' AND p.status='posted' AND p.post_at>=? "
            "GROUP BY a.video_id", (since,)).fetchall()
    return [dict(r) for r in rows]


async def refresh() -> str:
    """Save today's numbers for every posted auto video. Returns a short note for the page."""
    init()
    rows = _posted_auto()
    if not rows:
        return "No auto videos on YouTube yet."
    ids = [r["youtube_id"] for r in rows]
    counts: dict[str, dict] = {}
    for i in range(0, len(ids), 50):
        counts.update(await youtube.stats(ids[i:i + 50]))
    watch: dict[str, dict] = {}
    note = ""
    first = min(datetime.fromisoformat(r["posted_at"]) for r in rows).astimezone(config.TZ).date()
    try:
        watch = await youtube.watch_time(ids, first.isoformat(), datetime.now(config.TZ).date().isoformat())
    except PermissionError as e:
        note = str(e)
    except Exception as e:
        note = f"Watch time not read: {e}"[:200]
    with db.connect() as c:
        for r in rows:
            st, wt = counts.get(r["youtube_id"]), watch.get(r["youtube_id"]) or {}
            if st is None:
                continue
            c.execute(
                "INSERT INTO auto_stats(video_id,youtube_id,posted_at,views,likes,comments,avg_view_s,avg_view_pct,"
                "updated_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(video_id) DO UPDATE SET views=excluded.views, "
                "likes=excluded.likes, comments=excluded.comments, avg_view_s=COALESCE(excluded.avg_view_s, "
                "auto_stats.avg_view_s), avg_view_pct=COALESCE(excluded.avg_view_pct, auto_stats.avg_view_pct), "
                "updated_at=excluded.updated_at",
                (r["video_id"], r["youtube_id"], r["posted_at"], int(st.get("viewCount") or 0),
                 int(st.get("likeCount") or 0), int(st.get("commentCount") or 0), wt.get("avg_view_s"),
                 wt.get("avg_view_pct"), db.iso()))
    db.set_setting("auto_stats_note", note)
    db.log("video", f"Auto video results updated for {len(rows)} video(s)" + (f" ({note})" if note else ""))
    return note


async def daily() -> None:
    """Once a day after 06:00 IST (called every minute by the video loop)."""
    now = datetime.now(config.TZ)
    if now.hour < 6 or db.get_setting("auto_stats_day") == now.date().isoformat():
        return
    if not config.is_set("YOUTUBE_REFRESH_TOKEN"):
        return
    db.set_setting("auto_stats_day", now.date().isoformat())
    try:
        await refresh()
    except Exception as e:
        log.warning("auto video results failed: %s", e)
        db.log("error", f"Auto video results could not be read: {e}")


# ---------- report ----------

def rows() -> list[dict]:
    """Every auto video with numbers, with its tags."""
    init()
    with db.connect() as c:
        out = [dict(r) for r in c.execute(
            "SELECT s.*, a.kind, a.lang, a.slot_at, a.opening, a.look, a.music, a.slides, a.title FROM auto_stats s "
            "JOIN auto_plan a ON a.video_id=s.video_id ORDER BY s.posted_at DESC")]
    for r in out:
        slides = json.loads(r.pop("slides") or "[]")
        r["premium"] = "Yes" if any(s.get("premium") for s in slides) else "No"
        r["slot"] = datetime.fromisoformat(r["posted_at"]).astimezone(config.TZ).strftime("%H:%M")
        r["age_days"] = (db.now() - datetime.fromisoformat(r["posted_at"])).total_seconds() / 86400
    return out


def _label(dim: str, value: str) -> str:
    if dim == "lang":
        return lang.name(value or "en")
    if dim == "kind":
        from .autovideo import KINDS
        return KINDS.get(value, value)
    if dim == "music":
        return {k: name for k, name, _ in nonai.TRACKS}.get(value, value or "-")
    if dim == "look":
        return looks.LOOKS[value].name if value in looks.LOOKS else "Before 31 Dec"
    if dim == "opening":
        return (value or "old (none)").capitalize()
    return value


def _avg(xs: list[float | None]) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 1) if xs else None


def report() -> dict[str, Any]:
    """Averages per tag, only for videos up MIN_AGE_DAYS or more (fresh ones have not had their views yet)."""
    data = [r for r in rows() if r["age_days"] >= MIN_AGE_DAYS]
    tables = []
    for dim, heading in DIMENSIONS:
        groups: dict[str, list[dict]] = {}
        for r in data:
            groups.setdefault(str(r.get(dim) or ""), []).append(r)
        lines = [{"value": v, "label": _label(dim, v), "videos": len(g), "views": _avg([x["views"] for x in g]),
                  "likes": _avg([x["likes"] for x in g]), "watch_pct": _avg([x["avg_view_pct"] for x in g]),
                  "watch_s": _avg([x["avg_view_s"] for x in g]), "enough": len(g) >= MIN_VIDEOS}
                 for v, g in groups.items()]
        lines.sort(key=lambda x: (-(x["views"] or 0), x["label"]))
        tables.append({"dim": dim, "heading": heading, "lines": lines})
    return {"videos": len(data), "fresh": len(rows()) - len(data), "tables": tables,
            "overall": {"views": _avg([r["views"] for r in data]), "likes": _avg([r["likes"] for r in data]),
                        "watch_pct": _avg([r["avg_view_pct"] for r in data])},
            "note": db.get_setting("auto_stats_note") or "", "updated": db.get_setting("auto_stats_day") or "",
            "suggestions": suggestions(tables)}


def _best(table: dict) -> tuple[dict, dict] | None:
    """The clear winner of a table and the weakest choice, when both have enough videos."""
    ok = [x for x in table["lines"] if x["enough"] and x["views"] is not None]
    if len(ok) < 2:
        return None
    best = ok[0]
    others = [x for x in ok[1:]]
    avg_others = sum(x["views"] for x in others) / len(others)
    if best["views"] < BETTER * max(avg_others, 1):
        return None
    return best, ok[-1]


def suggestions(tables: list[dict] | None = None) -> list[dict]:
    """Plain rules, applied only when he presses Accept. Each: key, text, what it changes."""
    from . import autovideo
    tables = tables if tables is not None else report()["tables"]
    by = {t["dim"]: t for t in tables}
    done = set(db.get_setting("auto_sugg_done") or [])
    out: list[dict] = []
    ss = [f"{h:02d}:{m:02d}" for h, m in autovideo.slots()]
    slot_tab = _best(by["slot"]) if "slot" in by else None
    weakest_slot = ""
    if by.get("slot"):
        ok = [x for x in by["slot"]["lines"] if x["enough"] and x["value"] in ss]
        weakest_slot = ok[-1]["value"] if len(ok) >= 2 else ""
    for dim, setting, word in (("lang", "auto_langs", "language"), ("kind", "auto_kinds", "type")):
        win = _best(by[dim]) if dim in by else None
        if not win:
            continue
        best, _ = win
        cur = autovideo.lang_slots() if dim == "lang" else autovideo.kinds()
        # the weakest post time that does not use the winner yet; else any time that does not
        targets = [t for t in ([weakest_slot] if weakest_slot else []) + ss
                   if t in ss and cur[ss.index(t) % len(cur)] != best["value"]]
        if not targets:
            continue
        t = targets[0]
        key = f"{dim}:{t}:{best['value']}"
        if key in done:
            continue
        out.append({"key": key, "text": f"{best['label']} videos get {best['views']:g} views on average, "
                                        f"clearly more than the rest. Make the {t} video {best['label']}?",
                    "dim": dim, "slot": t, "value": best["value"], "setting": setting})
    for dim, setting, what in (("opening", "auto_opening_pref", "opening"), ("music", "auto_music_pref", "music")):
        win = _best(by[dim]) if dim in by else None
        if not win:
            continue
        best, _ = win
        if not best["value"] or db.get_setting(setting) == best["value"]:
            continue
        key = f"{dim}:{best['value']}"
        if key in done:
            continue
        out.append({"key": key, "text": f"The {best['label']} {what} gets {best['views']:g} views on average, "
                                        f"clearly more. Use it more often (6 of 10 videos)?",
                    "dim": dim, "value": best["value"], "setting": setting})
    if slot_tab:
        best, worst = slot_tab
        key = f"slot:{best['value']}:{worst['value']}"
        if key not in done:
            out.append({"key": key, "text": f"Videos posted at {best['value']} IST get the most views "
                                            f"({best['views']:g} on average); {worst['value']} gets the fewest. "
                                            "Move the {0} post time to a time near {1}? (change it under post times)"
                                            .format(worst["value"], best["value"]),
                        "dim": "slot", "info": True})
    return out


def accept(key: str) -> str:
    """Apply one suggestion. Returns what changed."""
    from . import autovideo
    sugg = {s["key"]: s for s in suggestions()}.get(key)
    if not sugg:
        raise ValueError("That suggestion is no longer there")
    msg = "Noted."
    if sugg["dim"] in ("lang", "kind"):
        ss = [f"{h:02d}:{m:02d}" for h, m in autovideo.slots()]
        cur = list(autovideo.lang_slots() if sugg["dim"] == "lang" else autovideo.kinds())
        cur = (cur * len(ss))[:len(ss)]
        cur[ss.index(sugg["slot"])] = sugg["value"]
        db.set_setting(sugg["setting"], ", ".join(cur))
        with db.connect() as c:   # plan the waiting videos again with the new setting
            c.execute("UPDATE auto_plan SET status='skipped', note='Planned again after a results suggestion' "
                      "WHERE status='planned'")
        autovideo.top_up()
        msg = f"Done: the {sugg['slot']} video is now {_label(sugg['dim'], sugg['value'])}."
    elif sugg["dim"] in ("opening", "music"):
        db.set_setting(sugg["setting"], sugg["value"])
        msg = f"Done: {_label(sugg['dim'], sugg['value'])} is now used in about 6 of 10 videos."
    dismiss(key)
    db.log("video", f"Results suggestion accepted: {sugg['text']}")
    return msg


def dismiss(key: str) -> None:
    done = list(db.get_setting("auto_sugg_done") or [])
    if key not in done:
        done.append(key)
    db.set_setting("auto_sugg_done", done[-100:])
