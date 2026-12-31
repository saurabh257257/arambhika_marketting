"""SQLite storage. One file, one connection per call, WAL mode."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS contacts (
    phone TEXT PRIMARY KEY,
    name TEXT DEFAULT '',
    opted_out INTEGER DEFAULT 0,
    takeover INTEGER DEFAULT 0,
    lead_score INTEGER DEFAULT 0,
    lead_reason TEXT DEFAULT '',
    lead_status TEXT DEFAULT 'new',
    summary TEXT DEFAULT '',
    last_inbound_at TEXT,
    last_message_at TEXT,
    unread INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT NOT NULL,
    direction TEXT NOT NULL,          -- in | out
    body TEXT NOT NULL DEFAULT '',
    kind TEXT DEFAULT 'text',
    status TEXT NOT NULL,             -- received | pending | sent | rejected | failed | blocked | draft
    author TEXT DEFAULT '',           -- customer | agent | saurabh
    wa_id TEXT UNIQUE,
    error TEXT DEFAULT '',
    meta TEXT DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_phone ON messages(phone, id);
CREATE INDEX IF NOT EXISTS idx_messages_status ON messages(status);

CREATE TABLE IF NOT EXISTS kb (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,               -- profile | tone | faq | policy | note
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    active INTEGER DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS products (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT DEFAULT '',
    url TEXT DEFAULT '',
    min_rate REAL,
    max_rate REAL,
    stock REAL,
    status TEXT DEFAULT '',
    description TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    level TEXT NOT NULL,              -- info | approval | lead | alert
    text TEXT NOT NULL,
    link TEXT DEFAULT '',
    seen INTEGER DEFAULT 0
);
"""

DEFAULT_SETTINGS: dict[str, Any] = {
    "kill_switch": False,          # stop all automatic sending
    "audience": "allowlist",       # allowlist | everyone
    "allowlist": [],               # phone numbers in international form, digits only
    "max_replies_per_number_per_day": 15,
    "max_sends_per_day": 200,
    "hot_lead_score": 70,
    "reply_model": "claude-opus-5-5",
    "reply_effort": "low",
    "store_product_url": "https://www.arambhika.com/product/",
    "zoho_org_id": "60084267850",
    "zoho_domain": "in",
    "video_daily": False,          # make a script every day at video_time
    "video_time": "10:00",
    "video_mode": "approval",      # approval | auto
    "video_language": "Simple Indian English with a few everyday Hindi words (light Hinglish), easy for an Indian English voice to read aloud",
    "heygen_avatar_id": "",
    "heygen_voice_id": "",
    "heygen_engine": "auto",          # auto = cheapest engine the chosen presenter allows
    "video_background": "#0f766e",
    "video_ad_style": True,           # add logo, product photo, fact tiles and contact bar around the presenter
    "ad_phone": "93155 45821",        # WhatsApp and call number shown on every video
    "ad_website": "www.arambhika.com",
    "youtube_privacy": "public",
    "instagram_mirror": True,         # a video posted on YouTube from the schedule also goes out as a Reel
    "login_required": False,        # off = dashboard opens without a password (owner chose this); turn on in Settings
    "password_hash": "",
    "owner_phone": "",              # owner's own WhatsApp; RESET from it sends a dashboard reset code
    "password_reset": {},
    "claude_monthly_budget_usd": 30,   # the agent stops calling Claude when this month's spend reaches it
    "agent_max_steps": 8,             # most tool steps for one WhatsApp reply
    "learn_daily": True,              # nightly review of chats that suggests new knowledge
    "learn_time": "21:00",
    "learn_last_day": "",
    # Videos > Auto Non-AI (autovideo.py): picture Shorts planned and made daily, posted only after his Approve
    "auto_on": True,
    "auto_slots": "09:00, 13:00, 17:00, 19:30",      # suggested YouTube post times, India time
    "auto_kinds": "mix, mix, mix, mix",  # type per slot: mix | showcase | cross | compare | guess | spotlight
    "auto_langs": "en, hi, en, rotate",                 # language per slot: en, hi, ... or rotate (next regional)
    "auto_regional": "mr, gu, ta, te, kn, bn, pa",      # the rotate order: Marathi, Gujarati, Tamil, Telugu, ...
    "auto_make_time": "07:00",                          # today's and tomorrow's videos are made from this time
    "auto_cooldown_days": 5,                            # a product is not used again for this many days
    "auto_max_waiting": 8,                              # no new videos while this many wait for his OK
    "auto_post": True,                                  # 21 Dec 2026: made videos are scheduled by themselves
    "auto_paused": False,                               # pause: nothing made, auto posts taken off the schedule
    "auto_daily_cap": 4,                                # at most this many auto videos post a day
    "auto_premium_words": "premium",                    # a product with one of these words gets the PREMIUM header
}


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(config.db_path(), timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init() -> None:
    with connect() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        if c.execute("SELECT COUNT(*) FROM kb").fetchone()[0] == 0:
            for kind, title, body in STARTER_KB:
                c.execute(
                    "INSERT INTO kb(kind,title,body,updated_at) VALUES(?,?,?,?)",
                    (kind, title, body, iso()),
                )
    from . import library  # product notes and files (late import: library uses db)
    library.init()


STARTER_KB = [
    ("profile", "About Arambhika",
     "Arambhika (Noida, India) supplies lithium battery pack parts to battery makers, OEMs and traders: "
     "battery cells, BMS, nickel strip, busbars, cell holders, battery casings and related items. "
     "Website: www.arambhika.com. YouTube: @Arambhika-Noida."),
    ("tone", "How to reply",
     "Reply like a helpful sales person from Arambhika on WhatsApp: short (1-4 lines), friendly, plain words. "
     "Answer in the customer's language (Hindi, English or Hinglish). Never invent prices, stock or delivery "
     "dates: if they are not in the product list or FAQ, say the team will confirm shortly. Ask one useful "
     "question at a time (quantity, cell type, city, use case). Never promise discounts."),
    ("policy", "Hand over to a person",
     "Hand over to Saurabh (needs_human) for: bulk or custom orders, complaints, payment or refund issues, "
     "anything about an existing order, or when the customer asks for a person."),
]


# ---------- settings ----------

def get_setting(key: str) -> Any:
    with connect() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is None:
        return DEFAULT_SETTINGS.get(key)
    return json.loads(row["value"])


def set_setting(key: str, value: Any) -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )


def all_settings() -> dict[str, Any]:
    out = dict(DEFAULT_SETTINGS)
    with connect() as c:
        for row in c.execute("SELECT key,value FROM settings"):
            out[row["key"]] = json.loads(row["value"])
    return out


# ---------- activity & notifications ----------

def log(kind: str, text: str) -> None:
    with connect() as c:
        c.execute("INSERT INTO activity(ts,kind,text) VALUES(?,?,?)", (iso(), kind, text[:2000]))


def notify(level: str, text: str, link: str = "") -> None:
    """Add an alert. The same unread alert is not added twice: the old one just moves to the top."""
    text = text[:500]
    with connect() as c:
        old = c.execute("SELECT id FROM notifications WHERE seen=0 AND level=? AND text=? ORDER BY id DESC LIMIT 1",
                        (level, text)).fetchone()
        if old:
            c.execute("UPDATE notifications SET ts=?, link=? WHERE id=?", (iso(), link, old["id"]))
        else:
            c.execute("INSERT INTO notifications(ts,level,text,link) VALUES(?,?,?,?)", (iso(), level, text, link))


def collapse_duplicate_alerts() -> int:
    """Mark older unread copies of the same alert as seen. Returns how many were hidden."""
    with connect() as c:
        cur = c.execute("UPDATE notifications SET seen=1 WHERE seen=0 AND id NOT IN "
                        "(SELECT MAX(id) FROM notifications WHERE seen=0 GROUP BY level, text)")
        return cur.rowcount


# ---------- contacts & messages ----------

def upsert_contact(phone: str, name: str = "") -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO contacts(phone,name,created_at) VALUES(?,?,?) ON CONFLICT(phone) DO UPDATE SET "
            "name=CASE WHEN excluded.name!='' AND contacts.name='' THEN excluded.name ELSE contacts.name END",
            (phone, name, iso()),
        )


def get_contact(phone: str) -> sqlite3.Row | None:
    with connect() as c:
        return c.execute("SELECT * FROM contacts WHERE phone=?", (phone,)).fetchone()


def update_contact(phone: str, **fields: Any) -> None:
    if not fields:
        return
    cols = ",".join(f"{k}=?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE contacts SET {cols} WHERE phone=?", (*fields.values(), phone))


def add_message(phone: str, direction: str, body: str, status: str, author: str,
                wa_id: str | None = None, kind: str = "text", meta: dict | None = None) -> int | None:
    """Insert a message. Returns None if wa_id was already stored (duplicate webhook)."""
    ts = iso()
    with connect() as c:
        try:
            cur = c.execute(
                "INSERT INTO messages(phone,direction,body,kind,status,author,wa_id,meta,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (phone, direction, body, kind, status, author, wa_id, json.dumps(meta or {}), ts),
            )
        except sqlite3.IntegrityError:
            return None
        if direction == "in":
            c.execute("UPDATE contacts SET last_inbound_at=?, last_message_at=?, unread=unread+1 WHERE phone=?",
                      (ts, ts, phone))
        else:
            c.execute("UPDATE contacts SET last_message_at=? WHERE phone=?", (ts, phone))
        return cur.lastrowid


def get_message(mid: int) -> sqlite3.Row | None:
    with connect() as c:
        return c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()


def update_message(mid: int, **fields: Any) -> None:
    cols = ",".join(f"{k}=?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE messages SET {cols} WHERE id=?", (*fields.values(), mid))


def history(phone: str, limit: int = 30) -> list[sqlite3.Row]:
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM messages WHERE phone=? ORDER BY id DESC LIMIT ?", (phone, limit)
        ).fetchall()
    return list(reversed(rows))


def latest_inbound_id(phone: str) -> int | None:
    with connect() as c:
        row = c.execute(
            "SELECT MAX(id) AS m FROM messages WHERE phone=? AND direction='in'", (phone,)
        ).fetchone()
    return row["m"] if row else None


def latest_inbound_text(phone: str, n: int = 3) -> str:
    """The customer's last few messages joined, to see what they asked for in the current burst."""
    with connect() as c:
        rows = c.execute("SELECT body FROM messages WHERE phone=? AND direction='in' ORDER BY id DESC LIMIT ?",
                         (phone, n)).fetchall()
    return "\n".join(r["body"] or "" for r in reversed(rows))


def start_of_day_utc() -> str:
    local = datetime.now(config.TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return iso(local.astimezone(timezone.utc))


def sent_today(phone: str | None = None) -> int:
    q = "SELECT COUNT(*) FROM messages WHERE direction='out' AND status='sent' AND created_at>=?"
    args: list[Any] = [start_of_day_utc()]
    if phone:
        q += " AND phone=?"
        args.append(phone)
    with connect() as c:
        return c.execute(q, args).fetchone()[0]


def replies_today(phone: str) -> int:
    """Agent replies sent today to one number. A reply split into several messages counts once."""
    with connect() as c:
        return c.execute("SELECT COUNT(*) FROM messages WHERE direction='out' AND status='sent' AND author='agent' "
                         "AND kind='text' AND created_at>=? AND phone=? "
                         "AND (meta NOT LIKE '%\"part\": %' OR meta LIKE '%\"part\": 0,%' OR meta LIKE '%\"part\": 0}%')",
                         (start_of_day_utc(), phone)).fetchone()[0]


def within_service_window(phone: str) -> bool:
    """WhatsApp allows free-form replies only within 24 h of the customer's last message."""
    contact = get_contact(phone)
    if not contact or not contact["last_inbound_at"]:
        return False
    last = datetime.fromisoformat(contact["last_inbound_at"])
    return now() - last < timedelta(hours=23, minutes=50)
