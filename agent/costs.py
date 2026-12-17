"""What the agent costs: Claude (Anthropic API), HeyGen, WhatsApp (Meta) and the DigitalOcean droplet.

Claude: real token counts the agent records on every call, priced with core.PRICES.
HeyGen: recorded when a video finishes, from its length and the engine's per-minute API price (an estimate,
HeyGen bills credits). WhatsApp: counted from the replies the agent sent, priced with Meta's India rate.
Droplet: a fixed monthly price spread over the days.

All sums are plain SQL on small tables, so the page opens at once with no calls to outside services.
"""
from __future__ import annotations

import calendar
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config, db

# Meta, from 1 Oct 2026: replies inside the 24 h customer service window ("service messages") are free for the
# first 1,000 per business number per month, then Rs 0.115 each to +91 numbers (before tax).
WA_FREE_PER_MONTH = 1000
WA_INR_PER_MESSAGE = 0.115

DEFAULTS = {
    "droplet_monthly_usd": 12.0,   # DigitalOcean basic droplet, 1 vCPU / 2 GB
    "usd_to_inr": 90.0,            # only to show rupees next to dollars; change on the Costs page
}

SERVICES = [
    ("claude", "Claude (Anthropic API)"),
    ("heygen", "HeyGen videos"),
    ("whatsapp", "WhatsApp (Meta)"),
    ("droplet", "Server (DigitalOcean)"),
]


def init() -> None:
    with db.connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS costs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, service TEXT NOT NULL, item TEXT DEFAULT '',
            usd REAL NOT NULL, estimate INTEGER DEFAULT 1, ref TEXT UNIQUE)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_costs_ts ON costs(ts)")
    backfill_heygen()


def setting(key: str) -> float:
    v = db.get_setting(key)
    try:
        return float(v) if v not in (None, "") else DEFAULTS[key]
    except (TypeError, ValueError):
        return DEFAULTS[key]


def add(service: str, usd: float, item: str = "", ref: str | None = None, ts: str | None = None,
        estimate: bool = True) -> None:
    """Record one cost. A ref is recorded only once, so a retry does not count twice."""
    with db.connect() as c:
        c.execute("INSERT OR IGNORE INTO costs(ts,service,item,usd,estimate,ref) VALUES(?,?,?,?,?,?)",
                  (ts or db.iso(), service, item, float(usd), 1 if estimate else 0, ref))


def heygen_usd(seconds: float, engine: str) -> float:
    from .video import ENGINE_PER_MIN
    return round(max(0.0, seconds) / 60 * ENGINE_PER_MIN.get(engine or "avatar_iii", ENGINE_PER_MIN["avatar_iii"]), 4)


def add_heygen(heygen_id: str, title: str, seconds: float, engine: str) -> None:
    from .video import ENGINE_NAMES
    name = ENGINE_NAMES.get(engine or "avatar_iii", engine)
    add("heygen", heygen_usd(seconds, engine), f"{title} ({round(seconds)} s, {name})", ref=f"heygen:{heygen_id}")


def backfill_heygen() -> None:
    """Videos HeyGen made before costs were recorded: estimate from the script length, cheapest engine."""
    from .video import est_seconds
    try:
        with db.connect() as c:
            rows = c.execute("SELECT v.heygen_id, v.title, v.script, v.created_at, v.engine FROM videos v "
                             "WHERE v.heygen_id!='' AND v.status NOT IN ('rendering','failed') AND NOT EXISTS "
                             "(SELECT 1 FROM costs k WHERE k.ref='heygen:' || v.heygen_id)").fetchall()
    except Exception:   # videos table not made yet
        return
    for r in rows:
        secs = est_seconds(r["script"] or "")
        engine = r["engine"] or "avatar_iii"
        add("heygen", heygen_usd(secs, engine), f"{r['title']} (about {secs} s, guessed from the script)",
            ref=f"heygen:{r['heygen_id']}", ts=r["created_at"])


# ---------- periods ----------

def _utc(dt: datetime) -> str:
    return db.iso(dt.astimezone(timezone.utc))


def periods(now: datetime | None = None) -> dict[str, tuple[datetime, datetime]]:
    """Today, the last 7 days (today included) and this month so far, in India time."""
    now = (now or datetime.now(config.TZ)).astimezone(config.TZ)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return {"today": (day, now), "week": (day - timedelta(days=6), now), "month": (day.replace(day=1), now)}


def _claude(start: datetime, end: datetime) -> float:
    with db.connect() as c:
        return c.execute("SELECT COALESCE(SUM(usd),0) FROM usage WHERE ts>=? AND ts<=?",
                         (_utc(start), _utc(end))).fetchone()[0]


def _recorded(service: str, start: datetime, end: datetime) -> float:
    with db.connect() as c:
        return c.execute("SELECT COALESCE(SUM(usd),0) FROM costs WHERE service=? AND ts>=? AND ts<=?",
                         (service, _utc(start), _utc(end))).fetchone()[0]


def _wa_sent(start: datetime, end: datetime) -> list[str]:
    with db.connect() as c:
        return [r[0] for r in c.execute("SELECT created_at FROM messages WHERE direction='out' AND status='sent' "
                                        "AND created_at>=? AND created_at<=? ORDER BY created_at",
                                        (_utc(start), _utc(end)))]


def whatsapp(start: datetime, end: datetime) -> tuple[float, int, int]:
    """(US$, messages sent, of them paid). Each month's first 1,000 replies are free."""
    rate = WA_INR_PER_MESSAGE / setting("usd_to_inr")
    month0 = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    sent = _wa_sent(month0, end)
    start_s, paid, count, n_month, month = _utc(start), 0, 0, 0, None
    for ts in sent:
        m = datetime.fromisoformat(ts).astimezone(config.TZ).strftime("%Y-%m")
        if m != month:
            month, n_month = m, 0
        n_month += 1
        if ts >= start_s:
            count += 1
            paid += n_month > WA_FREE_PER_MONTH
    return paid * rate, count, paid


def droplet(start: datetime, end: datetime) -> float:
    """Fixed monthly price spread evenly over the days of each month (whole days, today included)."""
    monthly, total = setting("droplet_monthly_usd"), 0.0
    d = start.date()
    while d <= end.date():
        total += monthly / calendar.monthrange(d.year, d.month)[1]
        d += timedelta(days=1)
    return round(total, 4)


def summary(now: datetime | None = None) -> dict[str, Any]:
    """Cost per service for today, the last 7 days and this month, with totals."""
    p = periods(now)
    rows: dict[str, dict[str, Any]] = {k: {"name": n} for k, n in SERVICES}
    wa_counts: dict[str, tuple[int, int]] = {}
    for key, (start, end) in p.items():
        rows["claude"][key] = _claude(start, end)
        rows["heygen"][key] = _recorded("heygen", start, end)
        usd, n, paid = whatsapp(start, end)
        rows["whatsapp"][key] = usd
        wa_counts[key] = (n, paid)
        rows["droplet"][key] = droplet(start, end)
    totals = {k: round(sum(r[k] for r in rows.values()), 4) for k in p}
    with db.connect() as c:
        videos = {k: c.execute("SELECT COUNT(*) FROM costs WHERE service='heygen' AND ts>=? AND ts<=?",
                               (_utc(s), _utc(e))).fetchone()[0] for k, (s, e) in p.items()}
        calls = {k: c.execute("SELECT COUNT(*) FROM usage WHERE ts>=? AND ts<=?",
                              (_utc(s), _utc(e))).fetchone()[0] for k, (s, e) in p.items()}
    return {"rows": [rows[k] | {"key": k} for k, _ in SERVICES], "totals": totals, "wa": wa_counts,
            "videos": videos, "calls": calls, "month_days": p["month"][1].day,
            "days_in_month": calendar.monthrange(p["month"][1].year, p["month"][1].month)[1]}


def daily(days: int = 14, now: datetime | None = None) -> list[dict[str, Any]]:
    """One row per day for the last `days` days, newest first."""
    now = (now or datetime.now(config.TZ)).astimezone(config.TZ)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=days - 1)
    s = _utc(start)
    out: dict[str, dict[str, float]] = {}
    for i in range(days):
        d = (start + timedelta(days=i))
        out[d.date().isoformat()] = {"claude": 0.0, "heygen": 0.0, "whatsapp": 0.0, "droplet": droplet(d, d)}

    def day_of(ts: str) -> str:
        return datetime.fromisoformat(ts).astimezone(config.TZ).date().isoformat()

    with db.connect() as c:
        for r in c.execute("SELECT ts, usd FROM usage WHERE ts>=?", (s,)):
            if day_of(r[0]) in out:
                out[day_of(r[0])]["claude"] += r[1] or 0
        for r in c.execute("SELECT ts, usd FROM costs WHERE service='heygen' AND ts>=?", (s,)):
            if day_of(r[0]) in out:
                out[day_of(r[0])]["heygen"] += r[1] or 0
    for d in out:
        day = datetime.fromisoformat(d).replace(tzinfo=config.TZ)
        out[d]["whatsapp"] = whatsapp(day, day + timedelta(days=1) - timedelta(seconds=1))[0]
    return [{"day": d, **v, "total": sum(v.values())} for d, v in sorted(out.items(), reverse=True)]


def recent_videos(limit: int = 10) -> list[dict[str, Any]]:
    with db.connect() as c:
        return [dict(r) for r in c.execute("SELECT ts, item, usd FROM costs WHERE service='heygen' "
                                           "ORDER BY ts DESC LIMIT ?", (limit,))]
