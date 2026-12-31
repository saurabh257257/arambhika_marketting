"""Videos > Auto Non-AI: picture Shorts planned and made every day by themselves, from the website products.

Saurabh (18 Dec 2026): every day 2 videos that each show up to 4 different products with full details, and 2
"cross" videos. We read "cross" as cross-selling: 3 or 4 parts from different categories that go into the same
battery pack ("buy these together"). A third type, "compare" (sizes of one product side by side), is built in too.
The types per slot are one setting (auto_kinds), so changing the mix is one edit on the Auto Non-AI page.

How it runs:
  * the plan always holds the next 5 (or more) videos: type, products, title, music and the suggested post time
  * 21 Dec 2026: the plan always covers today and tomorrow (all slots), and from auto_make_time each day the
    videos for today AND tomorrow are made, so tomorrow's posts are on the schedule a day ahead. Made with the
    normal Non-AI maker
    (nonai.py + slideshow.py: Pillow + ffmpeg, no Claude, no HeyGen, no cost) and land in the Library
  * 21 Dec 2026 (Saurabh: "can it be auto approved"): a made video goes on the YouTube schedule at its slot by
    itself (setting auto_post; off = the old approve-first). A video with a missing picture or product data is
    held for his OK instead. Pause (auto_paused) stops making and takes waiting auto posts off the schedule;
    at most auto_daily_cap auto videos post a day.
  * "Run now" makes the next planned video at once
Rules (21 Dec 2026): each product slide shows the product name, its technical details and its price, nothing else
(no SKU, no minimum order). The price is the website's own price (products.min_rate from the product page), never
written by us; a product without a price is never used. A product whose name or category has a "premium" word
(setting auto_premium_words) gets a PREMIUM header. Never over 30 seconds, a product is not used again for
auto_cooldown_days, product mix, order, music, moves and titles change every time. "Buy together" videos never
say how many parts (a pack uses many more parts than one video can show).
Variety (31 Dec 2026, Saurabh: "add variation so they don't look the same, add a catchy element"): each video gets
its own design (looks.py), opening hook and title (hooks.py), music and voice; products of the same family never come
in two videos in a row; the type changes from slot to slot ("mix"); two new types, guess the price and close-up.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any

from . import adstyle, config, db, hooks, lang, library, looks, nonai, slideshow, studio, video, ytmeta

log = logging.getLogger("agent.autovideo")

KINDS = {
    "showcase": "Product details",
    "cross": "Buy together",
    "compare": "Compare sizes",
    "guess": "Guess the price",
    "spotlight": "One product close-up",
}
MIX = "mix"              # slot setting: a different type every time
KIND_HELP = {
    "showcase": "3 or 4 different products, each with its picture, name, technical details and price",
    "cross": "Parts from different categories that go into one battery pack (cross-sell), with their prices",
    "compare": "2 to 4 sizes of the same kind of product side by side, with their prices",
    "guess": "2 products, a 3-2-1 countdown, then the website price; asks people to comment their guess",
    "spotlight": "One product: a fact or a warning, its details and price, and what it is used for",
}
PLAN_AHEAD = 5           # the tab always shows at least the next 5 planned videos
MAX_SECONDS_USED = 28    # slides + 2 s end card, safely under the 30 second rule
_bg: set[asyncio.Task] = set()

SCHEMA = """
CREATE TABLE IF NOT EXISTS auto_plan (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- showcase | cross | compare | guess | spotlight
    product_ids TEXT NOT NULL,       -- JSON list, in the order shown
    slides TEXT NOT NULL,            -- JSON: nonai slide plan (product id, picture number, 3 lines)
    per INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    tags TEXT NOT NULL,              -- JSON list without '#'
    music TEXT NOT NULL,
    slot_at TEXT NOT NULL,           -- suggested YouTube post time, UTC ISO
    status TEXT NOT NULL,            -- planned | making | made | failed | skipped
    video_id INTEGER,
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_auto_plan ON auto_plan(status, slot_at);
"""


def init() -> None:
    with db.connect() as c:
        c.executescript(SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(auto_plan)")}
        if "lang" not in cols:   # 21 Dec 2026: language of each video (English or an Indian language)
            c.execute("ALTER TABLE auto_plan ADD COLUMN lang TEXT DEFAULT 'en'")
            c.execute("UPDATE auto_plan SET status='skipped', note='Planned again with languages' WHERE status='planned'")
        if "hold" not in cols:   # 21 Dec 2026: why a made video was not put on the schedule by itself
            c.execute("ALTER TABLE auto_plan ADD COLUMN hold TEXT DEFAULT ''")
        if "opening" not in cols:   # 21 Dec 2026: how the first 2 seconds start (compared in the results report)
            c.execute("ALTER TABLE auto_plan ADD COLUMN opening TEXT DEFAULT ''")
        for col in ("look", "style", "hook", "title_tpl"):   # 31 Dec 2026: design, its options, opening line, title used
            if col not in cols:
                c.execute(f"ALTER TABLE auto_plan ADD COLUMN {col} TEXT DEFAULT ''")
        if not db.get_setting("auto_v3_done"):   # plans made before prices and the premium header: plan again
            c.execute("UPDATE auto_plan SET status='skipped', note='Planned again with prices' WHERE status='planned'")
    if not db.get_setting("auto_v3_done"):
        db.set_setting("auto_v3_done", True)


# ---------- settings ----------

def _clock(text: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", text or "")
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return None
    return int(m[1]), int(m[2])


def slots() -> list[tuple[int, int]]:
    """Post times per day (India time), sorted."""
    out = sorted({t for t in (_clock(x) for x in str(db.get_setting("auto_slots") or "").split(",")) if t})
    return out or [(9, 0), (13, 0), (17, 0), (19, 30)]


def kinds() -> list[str]:
    """Video type for each slot of the day (cycled when shorter than the slot list)."""
    out = [k.strip().lower() for k in str(db.get_setting("auto_kinds") or "").split(",") if k.strip().lower() in KINDS
           or k.strip().lower() == MIX]
    return out or [MIX]


def lang_slots() -> list[str]:
    """Language for each slot of the day: a language code or "rotate" (cycled when shorter than the slot list)."""
    out = [x.strip().lower() for x in str(db.get_setting("auto_langs") or "").split(",")
           if x.strip().lower() in lang.LANGS or x.strip().lower() == lang.ROTATE]
    return out or ["en", "hi", "en", lang.ROTATE]


def regional() -> list[str]:
    return [c.strip().lower() for c in str(db.get_setting("auto_regional") or "").split(",")
            if c.strip().lower() in lang.LANGS and c.strip().lower() != "en"] or list(lang.REGIONAL)


def premium_words() -> list[str]:
    return [w.strip().lower() for w in str(db.get_setting("auto_premium_words") or "").split(",") if w.strip()]


def is_premium(p: dict) -> bool:
    """Premium = a premium word (default "premium") as a whole word in the product's name or category.
    On arambhika.com the premium range is named like "Kapton Tape - 25mmX33mtr (Premium)" in "Tapes Premium"."""
    text = f"{p.get('name') or ''} {p.get('category') or ''}"
    return any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text, re.I) for w in premium_words())


def save_posting(auto_post: bool, paused: bool, daily_cap: int, premium: str | None = None) -> None:
    """The posting switches (also on the Schedule page): auto-post or approve-first, pause, videos a day."""
    was_paused = bool(db.get_setting("auto_paused"))
    db.set_setting("auto_post", bool(auto_post))
    db.set_setting("auto_paused", bool(paused))
    db.set_setting("auto_daily_cap", max(1, min(8, int(daily_cap))))
    if premium is not None:
        words = [w.strip() for w in premium.split(",") if w.strip()]
        db.set_setting("auto_premium_words", ", ".join(dict.fromkeys(words))[:200])
    if paused and not was_paused:
        n = unschedule_waiting()
        db.log("video", f"Auto videos paused ({n} scheduled auto post(s) taken off the schedule)")
    elif was_paused and not paused:
        db.log("video", "Auto videos running again")


def save_settings(on: bool, slot_text: str, kind_list: list[str], make_time: str, cooldown: int,
                  max_waiting: int, lang_list: list[str] | None = None, regional_list: list[str] | None = None) -> None:
    parsed = [t for t in (_clock(x) for x in slot_text.split(",")) if t]
    if not parsed:
        raise ValueError("Give at least one post time, like 09:00, 13:00")
    if len(parsed) > 8:
        raise ValueError("8 videos a day at most")
    if not _clock(make_time):
        raise ValueError("Make time must look like 07:00")
    ks = [k for k in kind_list if k in KINDS or k == MIX][:len(parsed)]
    ks += [MIX] * (len(parsed) - len(ks))
    keys = ("auto_slots", "auto_kinds", "auto_langs", "auto_regional")
    old = tuple(str(db.get_setting(k)) for k in keys)
    if lang_list is not None:
        ls = [x for x in lang_list if x in lang.LANGS or x == lang.ROTATE][:len(parsed)]
        ls += ["en"] * (len(parsed) - len(ls))
        db.set_setting("auto_langs", ", ".join(ls))
    if regional_list is not None:
        rs = [x for x in regional_list if x in lang.LANGS and x != "en"]
        if not rs:
            raise ValueError("Tick at least one language for the rotating slot")
        db.set_setting("auto_regional", ", ".join(dict.fromkeys(rs)))
    db.set_setting("auto_on", bool(on))
    db.set_setting("auto_slots", ", ".join(f"{h:02d}:{m:02d}" for h, m in sorted(set(parsed))))
    db.set_setting("auto_kinds", ", ".join(ks))
    db.set_setting("auto_make_time", "%02d:%02d" % _clock(make_time))
    db.set_setting("auto_cooldown_days", max(0, min(30, int(cooldown))))
    db.set_setting("auto_max_waiting", max(1, min(40, int(max_waiting))))
    if old != tuple(str(db.get_setting(k)) for k in keys):
        with db.connect() as c:   # plan again with the new times, types and languages
            c.execute("UPDATE auto_plan SET status='skipped', note='Plan changed in settings' WHERE status='planned'")
    db.log("video", "Auto Non-AI settings saved")
    top_up()


# ---------- product facts (only real website data; the price only from the site's own price field) ----------

GROUPS = [   # pack-building order for "buy together" videos
    ("holder", "Cell holder", ("holder",)),
    ("connect", "Cell connection", ("nickel", "busbar", "bus bar")),
    ("insulate", "Insulation", ("insulation", "epoxy")),
    ("wire", "Wiring", ("wire", "connector")),
    ("wrap", "Wrap and finish", ("tape", "pvc", "hst", "potting")),
]
USES = [   # plain "used for" line by category word
    ("nickel", "For spot welding cells in a battery pack"),
    ("holder", "Holds cells firmly in place in the pack"),
    ("busbar", "Joins cells for high-current packs"),
    ("bus bar", "Joins cells for high-current packs"),
    ("insulation", "Insulates cell terminals in the pack"),
    ("epoxy", "Insulation board for battery packs"),
    ("wire", "High-current wiring for battery packs"),
    ("connector", "Battery, charger and load connections"),
    ("potting", "Seals electronics against water and dust"),
    ("hst", "Heat-shrink wrap for packs and wires"),
    ("pvc", "Wraps and protects wires and packs"),
    ("tape", "Fixing, wrapping and insulating in packs"),
]
CELL_FORMATS = ("18650", "21700", "26650", "32650", "32140", "33140", "46800", "4680")
SPEC_KEYS = {"type", "cell format", "width", "thickness", "cell distance (cd)", "holder", "slit", "plating",
             "size", "length", "colour", "color", "material", "gauge", "grade", "current", "voltage", "capacity"}
_TAPE = re.compile(r"\d+(?:\.\d+)?\s*mm\s*[xX]\s*\d+(?:\.\d+)?\s*(?:mtr|m)\b", re.I)
_DIM = re.compile(r"\d+(?:\.\d+)?\s*[x×*X]\s*\d+(?:\.\d+)?(?:\s*[x×*X]\s*\d+(?:\.\d+)?)?\s*(?:mm|MM|mtr|MTR)?")
_ONE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:mm|MM|AWG|awg|sqmm|Ah|mtr|MTR)\b")
_BAD_SENTENCE = re.compile(r"\(SKU|\bRs\.?\s*\d|₹|minimum order|moq|gst invoice|sold per|price|per kg|per pcs", re.I)


def group_of(category: str) -> str:
    c = (category or "").lower()
    return next((g for g, _, words in GROUPS if any(w in c for w in words)), "")


def nice_name(name: str) -> str:
    """'CELL HOLDER 18650 (10X13)' -> 'Cell Holder 18650 (10X13)'. Words in capitals get a capital only."""
    words = []
    for w in " ".join((name or "").split()).split(" "):
        if w.isupper() and sum(ch.isalpha() for ch in w) > 3 and not re.search(r"\d", w):
            w = w.capitalize()
        words.append(w)
    return " ".join(words)


def clip(text: str, limit: int) -> str:
    """Cut at a word boundary, no dangling small word at the end."""
    text = " ".join((text or "").split()).strip(" .,;:-")
    if len(text) <= limit:
        return text
    cut = text[:limit + 1].rsplit(" ", 1)[0]
    if cut.count("(") > cut.count(")"):     # never stop inside brackets
        cut = cut[:cut.rindex("(")].rstrip() or cut
    parts = cut.split(" ")
    while len(parts) > 1 and parts[-1].lower() in {"a", "an", "the", "and", "or", "of", "for", "to", "in", "with", "on",
                                                     "cd"}:
        parts.pop()
    return " ".join(parts).strip(" .,;:-(")


def tidy_size(text: str) -> str:
    """'502*338*2MM' -> '502 x 338 x 2 mm', '48mmX50mtr' -> '48 mm x 50 m'."""
    t = re.sub(r"\s*[x×*X]\s*", " x ", text.strip())
    t = re.sub(r"(\d)\s*(mm|MM)\b", r"\1 mm", t)
    t = re.sub(r"(\d)\s*(mtr|MTR|m)\b", r"\1 m", t)
    return " ".join(t.split())


def sentence_line(sentences: list[str]) -> str:
    """The description's first plain sentence when it fits a line, or its first clause; else nothing."""
    for s in sentences[:2]:
        s = s.strip().rstrip(".")
        if len(s) <= 58:
            return s
        clause = s.split(", ")[0].strip()
        if 25 <= len(clause) <= 58 and not re.search(r"\bis an? [\w-]+$", clause):   # not "... is a flexible"
            return clause
    return ""


def label(category: str) -> str:
    return re.sub(r"\s+(General Use|Premium)$", "", category or "", flags=re.I).strip() or "Battery part"


def without_premium(name: str) -> str:
    """'Kapton Tape - 25mmX33mtr (Premium)' -> 'Kapton Tape - 25mmX33mtr' (the PREMIUM header says it already)."""
    out = name
    for w in premium_words():
        out = re.sub(rf"\s*\(\s*{re.escape(w)}\s*\)|\s*-\s*{re.escape(w)}$|\s+{re.escape(w)}$", "", out, flags=re.I)
    return out.strip() or name


def facts(p: dict) -> dict:
    """What a video can say about one product: all from the website's own product data, prices removed."""
    name = nice_name(p.get("name") or "")
    raw_line = (p.get("description") or "").split("\n")[0]
    first_line = adstyle.strip_prices(raw_line)
    specs = []   # "Width: 31 mm" pairs on the site's spec line (each value checked for prices on its own)
    for k, v in re.findall(r"([A-Z][A-Za-z ()]{1,26}):\s*(.+?)(?=\s+[A-Z][A-Za-z ()]{1,26}:|$)", raw_line):
        if k.strip().lower() in SPEC_KEYS and not _BAD_SENTENCE.search(v) and not adstyle.has_price(v):
            v = re.split(r"(?<=[a-z0-9)])\.\s", v.strip())[0].strip(" .")
            specs.append((k.strip().replace("Cell distance (CD)", "Cell distance"), clip(v, 30)))
    sizes = []
    for rx in (_TAPE, _DIM, _ONE):
        for m in rx.findall(name) or rx.findall(first_line):
            m = tidy_size(m)
            if m and m not in sizes and not any(m in s for s in sizes):
                sizes.append(m)
    fmt = next((f for f in CELL_FORMATS if f in (p.get("name") or "")), "")
    if fmt:   # the product name wins: one site page lists "Cell format: 32650" on a 2P(21700) strip (21 Dec 2026)
        specs = [(k, fmt if k.lower() == "cell format" and v != fmt else v) for k, v in specs]
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", first_line)   # "premium" only ever via the header
                 if s and not _BAD_SENTENCE.search(s) and ":" not in s and len(s) > 25
                 and not re.search(r"\bpremium\b", s, re.I)]
    cat = (p.get("category") or "").lower()
    use = next((u for w, u in USES if w in cat), "For lithium battery pack assembly")
    if fmt and ("holder" in cat or "nickel" in cat or "insulation" in cat):
        use = {"holder": f"Holds {fmt} cells firmly in place", "nickel": f"For spot welding {fmt} cell packs",
               "insulation": f"Insulates {fmt} cell terminals"}[next(w for w in ("holder", "nickel", "insulation")
                                                                     if w in cat)]
    try:
        pics = len(library.zoho_image_urls(p))
    except Exception:
        pics = 1
    premium = is_premium(p)
    return {"id": p["id"], "name": name, "short": clip(without_premium(name) if premium else name, 46),
            "category": p.get("category") or "", "family": hooks.family(p.get("category") or ""),
            "noun": hooks.noun(without_premium(name)),
            "label": label(p.get("category") or ""), "group": group_of(p.get("category") or ""),
            "specs": specs, "sizes": sizes, "format": fmt, "use": use,
            "sentence": sentence_line(sentences), "price": price_text(p), "premium": premium,
            "pics": max(1, pics), "link": library.product_link(p)}


UNITS = {"pcs": "pc", "pc": "pc", "piece": "pc", "pieces": "pc", "nos": "pc", "kg": "kg", "kgs": "kg", "m": "m",
         "mtr": "m", "meter": "m", "metre": "m", "roll": "roll", "rolls": "roll", "set": "set", "pack": "pack"}


def rupees(value: float) -> str:
    """183.28 -> '₹183.28', 4350 -> '₹4,350', 120000 -> '₹1,20,000' (Indian grouping)."""
    whole, paise = divmod(round(float(value) * 100), 100)
    digits = str(int(whole))
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        head = ",".join(([head[:len(head) % 2]] if len(head) % 2 else []) + [head[i:i + 2] for i in range(len(head) % 2, len(head), 2)])
        digits = f"{head},{tail}"
    return f"₹{digits}" + (f".{paise:02d}" if paise else "")


def price_value(p: dict) -> float | None:
    """The website's price (schema.org offer price, saved as min_rate by the daily sync). None = no price."""
    try:
        v = float(p.get("min_rate"))
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def price_text(p: dict) -> str:
    """'₹183.28 / pc' from the site's own price and unit ("Rs 183.28 per Pcs"). '' when the site has no price."""
    v = price_value(p)
    if v is None:
        return ""
    m = re.search(r"\bRs\.?\s*[\d,.]+\s+per\s+([A-Za-z]+)", p.get("description") or "")
    unit = (m.group(1) if m else (p.get("unit") or "")).strip().lower()
    unit = UNITS.get(unit, unit if unit.isalpha() and len(unit) <= 6 else "")
    return rupees(v) + (f" / {unit}" if unit else "")


def size_line(f: dict) -> str:
    if f["specs"]:
        keep = [f"{k} {v}" for k, v in f["specs"] if k.lower() in ("width", "thickness", "size", "length",
                                                                   "cell distance", "gauge", "capacity")]
        if keep:
            return clip(" · ".join(keep[:2]), 58)
    if f["sizes"]:
        m = re.fullmatch(r"(\d{1,2})\s*[xX]\s*(\d{1,2})", f["sizes"][0])
        if m and f["group"] == "holder":
            return f"{m[1]} x {m[2]} cell layout" + (f" · {f['format']} cells" if f["format"] else "")
        return clip("Size " + " · ".join(f["sizes"][:2]), 58)
    if f["format"]:
        return f"For {f['format']} cells"
    return clip(f["label"], 58)


def spec_line(f: dict) -> str:
    """A second technical line: the specs not shown yet, else the description's first plain sentence, else what
    it is used for. Never SKU, minimum order or service text."""
    rest = [f"{v}" if k.lower() in ("holder", "slit", "type") else f"{k} {v}" for k, v in f["specs"]
            if k.lower() not in ("width", "thickness", "size", "length", "cell distance", "gauge", "capacity")]
    if rest:
        return clip(" · ".join(rest[:2]), 58)
    line = f["sentence"] or f["use"]
    return "" if line == size_line(f) else line


def product_slide(f: dict, pic: int = 0) -> dict:
    """One product picture: name, technical details, price (and the PREMIUM header when it is premium)."""
    return {"kind": "product", "id": f["id"], "pic": pic, "lines": [f["short"], size_line(f), spec_line(f)],
            "price": f["price"], "premium": f["premium"]}


# ---------- choosing products ----------

def _products() -> list[dict]:
    """Website products with a price and at least one picture (Cells and BMS are already left out by the daily
    sync). A product without a price on the website is never put in a video."""
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM products WHERE COALESCE(visible,1)=1")]
    out = []
    for r in rows:
        if price_value(r) is None:
            continue
        try:
            if library.zoho_image_urls(r):
                out.append(r)
        except Exception:
            continue
    return out


def recent_ids(days: int | None = None) -> set[str]:
    """Products used in a picture video or planned auto video in the last few days (or still planned)."""
    days = int(db.get_setting("auto_cooldown_days") if days is None else days)
    since = db.iso(db.now() - timedelta(days=days))
    used: set[str] = set()
    with db.connect() as c:
        for r in c.execute("SELECT product_ids FROM auto_plan WHERE status!='skipped' AND (slot_at>=? OR "
                           "status='planned')", (since,)):
            used.update(json.loads(r["product_ids"] or "[]"))
        for r in c.execute("SELECT product_ids FROM videos WHERE source=? AND created_at>=? AND "
                           "status!='rejected'", (nonai.SOURCE, since)):
            try:
                used.update(json.loads(r["product_ids"] or "[]"))
            except ValueError:
                pass
    return used


def _fresh(pool: list[dict], used: set[str]) -> list[dict]:
    """Products not used lately; when too few are left, the least recently used come back."""
    fresh = [p for p in pool if p["id"] not in used]
    return fresh if len(fresh) >= 8 else pool


def neighbours(at: datetime, skip_id: int = 0) -> tuple[set[str], list[set[str]]]:
    """Product families in the videos right before and after this post time, and in the last 10 videos before it
    (newest first)."""
    when = db.iso(at.astimezone(timezone.utc))
    with db.connect() as c:
        before = c.execute("SELECT product_ids FROM auto_plan WHERE status NOT IN ('skipped','failed') AND slot_at<? "
                           "AND id!=? ORDER BY slot_at DESC LIMIT 10", (when, skip_id)).fetchall()
        after = c.execute("SELECT product_ids FROM auto_plan WHERE status NOT IN ('skipped','failed') AND slot_at>? "
                          "AND id!=? ORDER BY slot_at LIMIT 1", (when, skip_id)).fetchall()
        cats = {r["id"]: hooks.family(r["category"] or "") for r in c.execute("SELECT id, category FROM products")}
    fams = [{cats[i] for i in json.loads(r["product_ids"] or "[]") if i in cats} for r in [*before, *after]]
    old = fams[:len(before)]
    return (old[0] if old else set()) | (fams[-1] if after else set()), old


def pick(kind: str, rng: random.Random, used: set[str], near: set[str] = frozenset(),
         old: list[set[str]] | None = None) -> list[dict]:
    """Products for one video. Families in near (the videos next to it) are left out as long as enough others are
    there, and families not seen for longest come first, so no part shows up again and again."""
    pool = _products()
    if not pool:
        return []
    fresh = _fresh(pool, used)
    by_family: dict[str, list[dict]] = {}
    for p in fresh:
        by_family.setdefault(hooks.family(p.get("category") or ""), []).append(p)
    tired = {f: sum(10 - i for i, fams in enumerate(old or []) if f in fams) + rng.random() * 6 for f in by_family}
    order = sorted(by_family, key=lambda f: (f in near, tired[f]))      # best first
    rested = [f for f in order if f not in near]
    if kind == "cross":
        group = {g: [f for f in order if group_of(by_family[f][0].get("category") or "") == g] for g, _, _ in GROUPS}
        ready = [g for g, fs in group.items() if fs]
        ready.sort(key=lambda g: order.index(group[g][0]))
        want = max(3, min(rng.choice((3, 4)), sum(1 for g in ready if group[g][0] not in near)))
        if len(ready) >= 3:
            out, fmt = [], ""
            for g in [g for g, _, _ in GROUPS if g in ready[:want]]:
                options = by_family[group[g][0]]
                if fmt:   # parts for the same cell size go together
                    sized = lambda ps: [p for p in ps if fmt in (p.get("name") or "")]
                    same_family = [p for p in pool if hooks.family(p.get("category") or "") == group[g][0]]
                    options = (sized(options) or sized(same_family)     # better one used lately than a wrong size
                               or [p for p in options if not any(x in p["name"] for x in CELL_FORMATS)] or options)
                p = rng.choice(options)
                fmt = fmt or next((f for f in CELL_FORMATS if f in (p.get("name") or "")), "")
                out.append(p)
            return out
        kind = "showcase"
    if kind == "compare":
        for f in order:
            by_cat: dict[str, list[dict]] = {}
            for p in by_family[f]:
                by_cat.setdefault((p.get("category") or "", hooks.noun(nice_name(p.get("name") or ""))), []).append(p)
            sizes = [ps for ps in by_cat.values() if len(ps) >= 2]
            if sizes:
                ps = rng.choice(sizes)
                return rng.sample(ps, min(len(ps), rng.choice((2, 3, 4))))
        kind = "showcase"
    want = {"spotlight": 1, "guess": 2}.get(kind) or rng.choice((3, 3, 4))
    names = rested if len(rested) >= want else order
    out = [rng.choice(by_family[f]) for f in names[:want]]
    left = [p for p in fresh if p not in out]
    while len(out) < min(want, 2 if kind == "guess" else 3) and left:   # very small catalogue: fill up with any
        out.append(left.pop(rng.randrange(len(left))))
    return out


TARGET_SECONDS = 20     # 21 Dec 2026: aim for 15-20 s Shorts (watched to the end more often); 30 s stays the hard limit


def per_for(n_slides: int) -> int:
    """Seconds per picture: the longest that keeps the video at TARGET_SECONDS, else under the 30 s rule."""
    for limit in (TARGET_SECONDS, MAX_SECONDS_USED):
        fits = [x for x in nonai.PER_CHOICES if n_slides * x + slideshow.END_SECONDS <= limit]
        if fits:
            return max(fits)
    return min(nonai.PER_CHOICES)


OPENINGS, OPENINGS_FOR = hooks.OPENINGS, hooks.OPENINGS_FOR
HOOK_SECONDS = 3
REVEAL_SECONDS = 5       # guess the price: question, 3-2-1, then the price long enough to read


def total_seconds(slides: list[dict], per: int) -> int:
    return int(sum(float(s.get("sec") or per) for s in slides) + slideshow.END_SECONDS)


def build_slides(kind: str, fs: list[dict], rng: random.Random, opening: str = "",
                 seen: set[str] | None = None) -> list[dict]:
    """The slide plan for nonai.create: the hook (first 2 to 3 seconds, hooks.py), then one picture per product with
    its name, technical details and price. "product" has no hook picture and starts on the first product.
    seen: opening lines used lately, not used again while there are others.
    Nothing says how many parts there are (a battery pack uses many more than one video shows)."""
    opening = opening if opening in OPENINGS_FOR.get(kind, ()) else OPENINGS_FOR.get(kind, ("product",))[0]
    out: list[dict] = []
    if opening != "product":
        rows = hooks.choices(opening, kind, fs[0]) or hooks.choices("question", kind, fs[0])
        new = [x for x in rows if x[0] not in (seen or set())] or rows
        first, second = rng.choice(new)
        out.append({"kind": "product", "id": fs[0]["id"], "pic": 0, "lines": [first, clip(second, 58), ""],
                    "hook": True, "close": True, "sticker": hooks.STICKERS.get(opening, ""), "sec": HOOK_SECONDS})
    if kind == "guess":
        for f in fs:
            s = product_slide(f)
            s["lines"][2] = ""
            out.append({**s, "reveal": True, "sec": REVEAL_SECONDS})
        out.append({"kind": "product", "id": fs[-1]["id"], "pic": 0, "lines": list(rng.choice(hooks.GUESS_CLOSE)),
                    "close": True, "sec": HOOK_SECONDS})
        return out
    if kind == "spotlight":
        f = fs[0]
        main = product_slide(f, 1 if f["pics"] > 1 else 0)
        out.append({**main, "sec": 5})
        about = [x for x in dict.fromkeys((f["use"], f["sentence"], *[f"{k} {v}" for k, v in f["specs"][2:4]]))
                 if x and x not in main["lines"]]
        out.append({"kind": "product", "id": f["id"], "pic": 2 if f["pics"] > 2 else 0,
                    "lines": ["Where is it used?", f["use"], next((x for x in about if x != f["use"]), "")],
                    "close": True, "sec": 4})
        out.append({"kind": "product", "id": f["id"], "pic": 0,
                    "lines": ["Need another size?" if f["sizes"] else "Want to know more?", "Ask on WhatsApp", ""], "close": True, "sec": HOOK_SECONDS})
        return out
    pic = (lambda f: 1 if f["pics"] > 1 else 0) if kind == "cross" and out else (lambda f: 0)
    out += [product_slide(f, pic(f)) for f in fs]
    if opening == "wait":
        out[-1]["sticker"] = "LAST ONE"
    if kind == "cross":
        out.append({"kind": "product", "id": fs[-1]["id"], "pic": 0, "lines": list(rng.choice(hooks.CROSS_CLOSE)),
                    "close": True})
    return out


# ---------- titles, description, hashtags ----------

INTRO = {
    "showcase": "Battery pack parts with their size, specs and price.",
    "cross": "Parts that go into the same battery pack, and many more on our website. Order them together from one supplier.",
    "compare": "Different options side by side with their prices, so you pick the right one.",
    "guess": "Can you guess the price before the countdown ends? Tell us your guess in the comments.",
    "spotlight": "One battery pack part up close: its size, what it is used for and its price.",
}
KIND_TAGS = {"showcase": ["BatteryParts", "BatteryPackParts", "Specs"],
             "cross": ["BatteryPackKit", "BuyTogether", "BatteryPackAssembly", "DIYBattery"],
             "compare": ["SizeGuide", "Comparison", "WhichOne"],
             "guess": ["GuessThePrice", "PriceChallenge", "Quiz"],
             "spotlight": ["DidYouKnow", "BatteryTips", "HowItsUsed"]}


def _recent_titles() -> set[str]:
    with db.connect() as c:
        return {r["title"].lower() for r in c.execute("SELECT title FROM auto_plan ORDER BY id DESC LIMIT 40")}


def _recent(column: str, limit: int = 20) -> list[str]:
    """What the last videos used in this column, newest first (skipped plans do not count)."""
    with db.connect() as c:
        return [r[0] for r in c.execute(f"SELECT {column} FROM auto_plan WHERE status!='skipped' AND {column}!='' "
                                        "ORDER BY id DESC LIMIT ?", (limit,))]


def write_title(kind: str, fs: list[dict], rng: random.Random, opening: str = "", hook: str = "") -> tuple[str, str]:
    """(title, the pattern it was made from). Half the time from the opening (did you know, guess the price...),
    else from the video type; patterns used lately wait their turn."""
    second = next((f["noun"] for f in fs if f["noun"] != fs[0]["noun"]), fs[0]["label"])
    vals = {"noun": fs[0]["noun"], "b": second, "last": fs[-1]["noun"], "fact": hook, "warn": hook}
    seen, late = _recent_titles(), _recent("title_tpl", 24)
    special = hooks.TITLES_BY_OPENING.get(opening, []) if hook or opening not in ("fact", "warning") else []
    options = special + [t for t in hooks.TITLES[kind] if t not in special]
    if kind != "compare" and len({f["noun"] for f in fs}) == 1:     # nothing to put beside it
        options = [t for t in options if "{b}" not in t and "{last}" not in t] or options
    rng.shuffle(options)
    last = {t: late.index(t) for t in options if t in late}
    options.sort(key=lambda t: (t in last, -last.get(t, 0), t not in special))
    for t in options:
        title = ytmeta.final_title(t.format(**vals)[:88])
        if title.lower() not in seen:
            return title, t
    t = options[0]
    return ytmeta.final_title(t.format(**vals)[:80] + f" ({datetime.now(config.TZ):%d %b})"), t


def write_details(kind: str, fs: list[dict]) -> tuple[str, list[str]]:
    """The YouTube description and hashtags."""
    phone, site = ytmeta._contact()
    lines = [INTRO[kind], ""]
    for f in fs:
        lines.append(f"• {f['name']}" + (f" - {f['price']}" if f["price"] else "")
                     + (f": {f['link']}" if f["link"] else ""))
    lines += ["", "Prices as listed on arambhika.com today. GST invoice, delivery across India.",
              f"WhatsApp / Call {phone}", site]
    description = "\n".join(lines)
    words = ["Arambhika", *[f["label"] for f in fs], *[f["format"] for f in fs if f["format"]],
             *[s for f in fs for s in f["sizes"][:1] if re.fullmatch(r"\d+AWG", s, re.I)], *KIND_TAGS[kind], *ytmeta.BASE_TAGS[2:],
             *ytmeta.TOPUP]
    return description, ytmeta.clean_tags(words)


# ---------- the plan ----------

def _slot_times(after: datetime, count: int) -> list[datetime]:
    """The next `count` post slots after `after` (aware datetimes in India time)."""
    out: list[datetime] = []
    day = after.astimezone(config.TZ).date()
    while len(out) < count:
        for h, m in slots():
            t = datetime.combine(day, dtime(h, m), config.TZ)
            if t > after:
                out.append(t)
                if len(out) == count:
                    break
        day += timedelta(days=1)
    return out


def kind_for(at: datetime) -> str:
    local = at.astimezone(config.TZ)
    hm = (local.hour, local.minute)
    ss, ks = slots(), kinds()
    i = ss.index(hm) if hm in ss else 0
    return ks[i % len(ks)]


def lang_for(at: datetime) -> str:
    """The language of the video at this slot. "rotate" = the next regional language, a new one each day."""
    local = at.astimezone(config.TZ)
    hm = (local.hour, local.minute)
    ss, ls = slots(), lang_slots()
    i = ss.index(hm) if hm in ss else 0
    code = ls[i % len(ls)]
    if code == lang.ROTATE:
        order = regional()
        code = order[local.date().toordinal() % len(order)]
    return lang.valid(code)


def _least_used(column: str, options: list[str], rng: random.Random) -> str:
    """The option used least in the last 20 plans (ties at random): even variety, so results can be compared."""
    with db.connect() as c:
        recent = [r[0] for r in c.execute(f"SELECT {column} FROM auto_plan WHERE status!='skipped' "
                                          "ORDER BY id DESC LIMIT 20")]
    counts = {o: recent.count(o) for o in options}
    low = min(counts.values())
    return rng.choice([o for o in options if counts[o] == low])


def _preferred(setting: str, options: list[str], rng: random.Random) -> str:
    """A suggestion he accepted (results report): that choice 60% of the time, the rest stays varied."""
    pref = str(db.get_setting(setting) or "")
    return pref if pref in options and rng.random() < 0.6 else ""


def _turn(column: str, options: list[str], rng: random.Random, gap: int) -> str:
    """The option used least lately, and never one of the last gap videos' (as long as others are left)."""
    late = _recent(column, 20)
    free = [o for o in options if o not in late[:gap]] or options
    low = min(late.count(o) for o in free)
    return rng.choice([o for o in free if late.count(o) == low])


def _kind(rng: random.Random) -> str:
    """The type for a "change every time" slot: never the type of the last 2 videos."""
    return _turn("kind", list(KINDS), rng, 2)


def _style(rng: random.Random, at: datetime) -> dict:
    """The design of one video: look, side of the text, voice."""
    local, ss = at.astimezone(config.TZ), slots()
    n = local.date().toordinal() + (ss.index((local.hour, local.minute)) if (local.hour, local.minute) in ss else 0)
    return {"look": _turn("look", looks.KEYS, rng, 3), "flip": rng.random() < 0.4, "female": bool(n % 2)}


def _music(rng: random.Random, avoid: str) -> str:
    """Only the catchy, beat-driven tracks (21 Dec 2026), never the same one twice in a row, the least used first."""
    pool = [k for k in nonai.CATCHY if nonai.track_path(k)] or [k for k, _, _ in nonai.TRACKS]
    keys = [k for k in pool if k != avoid] or pool
    return _preferred("auto_music_pref", keys, rng) or _turn("music", keys, rng, 3)


def _opening(kind: str, rng: random.Random) -> str:
    options = list(OPENINGS_FOR.get(kind, ("product",)))
    return _preferred("auto_opening_pref", options, rng) or _turn("opening", options, rng, 1)


def plan_one(kind: str, at: datetime, rng: random.Random | None = None, used: set[str] | None = None,
             last_music: str = "", language: str = "", plan_id: int = 0) -> dict | None:
    rng = rng or random.Random()
    used = recent_ids() if used is None else used
    if kind not in KINDS:
        kind = _kind(rng)
    chosen = pick(kind, rng, used, *neighbours(at, plan_id))
    if not chosen or (kind != "spotlight" and len(chosen) < 2):
        return None
    if kind == "cross" and len({group_of(p.get("category") or "") for p in chosen}) < 3:
        kind = "showcase"
    if kind == "compare" and len({p.get("category") for p in chosen}) != 1:
        kind = "showcase"
    fs = [facts(p) for p in chosen]
    opening = _opening(kind, rng)
    if opening in ("fact", "warning") and kind in ("showcase", "compare"):   # start with a product it fits
        fs.sort(key=lambda f: not hooks.choices(opening, kind, f))
    if opening in ("fact", "warning") and not hooks.choices(opening, kind, fs[0]):
        opening = "question"
    slides = build_slides(kind, fs, rng, opening, set(_recent("hook", 16)))
    hook = slides[0]["lines"][0] if slides[0].get("hook") else ""
    title, title_tpl = write_title(kind, fs, rng, opening, hook)
    description, tags = write_details(kind, fs)
    style = _style(rng, at)
    return {"kind": kind, "product_ids": [f["id"] for f in fs], "slides": slides, "per": per_for(len(slides)),
            "opening": opening, "hook": hook, "title_tpl": title_tpl, "look": style["look"], "style": style,
            "title": title, "description": description, "tags": tags, "music": _music(rng, last_music),
            "slot_at": db.iso(at.astimezone(timezone.utc)), "lang": lang.valid(language) if language else lang_for(at)}


def _look_cols(p: dict) -> tuple:
    return p.get("look") or "", json.dumps(p.get("style") or {}), p.get("hook") or "", p.get("title_tpl") or ""


def _insert(p: dict) -> int:
    with db.connect() as c:
        return c.execute(
            "INSERT INTO auto_plan(kind,product_ids,slides,per,title,description,tags,music,slot_at,status,created_at,"
            "lang,opening,look,style,hook,title_tpl) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p["kind"], json.dumps(p["product_ids"]), json.dumps(p["slides"]), p["per"], p["title"], p["description"],
             json.dumps(p["tags"]), p["music"], p["slot_at"], "planned", db.iso(), p.get("lang") or "en",
             p.get("opening") or "", *_look_cols(p))).lastrowid


def _end_of_tomorrow() -> datetime:
    return datetime.combine(datetime.now(config.TZ).date() + timedelta(days=2), dtime(0, 0), config.TZ)


def top_up() -> int:
    """Keep at least PLAN_AHEAD videos planned AND every slot until the end of tomorrow planned (so tomorrow's
    four are visible a day ahead), on the next free slots. Returns how many were added."""
    with db.connect() as c:
        planned = c.execute("SELECT COUNT(*) FROM auto_plan WHERE status='planned'").fetchone()[0]
        last = c.execute("SELECT MAX(slot_at) AS m FROM auto_plan WHERE status!='skipped'").fetchone()["m"]
        last_music = (c.execute("SELECT music FROM auto_plan ORDER BY id DESC LIMIT 1").fetchone() or {"music": ""})["music"]
    start = max(datetime.fromisoformat(last) if last else db.now(), db.now())
    horizon = _end_of_tomorrow()
    times = []
    for at in _slot_times(start, PLAN_AHEAD + 2 * len(slots())):
        if len(times) >= max(0, PLAN_AHEAD - planned) and at >= horizon:
            break
        times.append(at)
    if not times:
        return 0
    used = recent_ids()
    rng = random.Random()
    added = 0
    for at in times:
        p = plan_one(kind_for(at), at, rng, used, last_music)
        if not p:
            break
        _insert(p)
        used.update(p["product_ids"])
        last_music = p["music"]
        added += 1
    return added


def replan(plan_id: int, kind: str = "", language: str = "") -> None:
    """Choose other products for one planned video (same time; same type and language unless given)."""
    with db.connect() as c:
        r = c.execute("SELECT * FROM auto_plan WHERE id=? AND status='planned'", (plan_id,)).fetchone()
    if not r:
        raise ValueError("That video is not waiting in the plan")
    kind = kind if kind in KINDS else r["kind"]
    used = recent_ids() | set(json.loads(r["product_ids"]))
    p = plan_one(kind, datetime.fromisoformat(r["slot_at"]), used=used, last_music=r["music"],
                 language=language or r["lang"] or "en", plan_id=plan_id)
    if not p:
        raise ValueError("No other products to choose from")
    with db.connect() as c:
        c.execute("UPDATE auto_plan SET kind=?,product_ids=?,slides=?,per=?,title=?,description=?,tags=?,music=?,"
                  "lang=?,opening=?,look=?,style=?,hook=?,title_tpl=? WHERE id=?", (p["kind"], json.dumps(p["product_ids"]), json.dumps(p["slides"]),
                                                  p["per"], p["title"], p["description"], json.dumps(p["tags"]),
                                                  p["music"], p["lang"], p["opening"], *_look_cols(p), plan_id))


def change(plan_id: int, kind: str, language: str) -> None:
    """His choice of type and language for one planned video. Same language and type: nothing changes."""
    if kind not in KINDS:
        raise ValueError("Unknown video type")
    if language not in lang.LANGS:
        raise ValueError("Unknown language")
    r = _row(plan_id)
    if not r or r["status"] != "planned":
        raise ValueError("That video is not waiting in the plan")
    if r["kind"] == kind and (r["lang"] or "en") == language:
        return
    if r["kind"] == kind:   # only the language: same products, the text is written in the new language when made
        with db.connect() as c:
            c.execute("UPDATE auto_plan SET lang=? WHERE id=?", (language, plan_id))
        return
    replan(plan_id, kind, language)


def skip(plan_id: int) -> None:
    with db.connect() as c:
        c.execute("UPDATE auto_plan SET status='skipped', note='Skipped by you' WHERE id=? AND status='planned'",
                  (plan_id,))
    top_up()


# ---------- making ----------

def _row(plan_id: int):
    with db.connect() as c:
        return c.execute("SELECT * FROM auto_plan WHERE id=?", (plan_id,)).fetchone()


def missing_data(product_ids: list[str]) -> str:
    """Why these products can't go in a video any more ('' = all fine): gone from the website, or no price or
    picture there now."""
    with db.connect() as c:
        rows = {r["id"]: dict(r) for r in c.execute(
            f"SELECT * FROM products WHERE id IN ({','.join('?' * len(product_ids))})", product_ids)}
    for pid in product_ids:
        r = rows.get(pid)
        if not r:
            return "a product is no longer on the website"
        if price_value(r) is None:
            return f"no price on the website for {nice_name(r['name'])}"
        try:
            if not library.zoho_image_urls(r):
                return f"no picture on the website for {nice_name(r['name'])}"
        except Exception:
            return f"no picture on the website for {nice_name(r['name'])}"
    return ""


def start(plan_id: int) -> int:
    """Turn one planned row into a Library video (status making). The caller runs nonai.make(video id).
    A product that lost its price or picture, or left the website: other products are chosen; if none fit,
    the video is skipped (ValueError)."""
    r = _row(plan_id)
    if not r or r["status"] != "planned":
        raise ValueError("That video is not waiting in the plan")
    why = missing_data(json.loads(r["product_ids"]))
    if why:
        try:
            replan(plan_id)
        except ValueError:
            with db.connect() as c:
                c.execute("UPDATE auto_plan SET status='skipped', note=? WHERE id=?", (f"Skipped: {why}", plan_id))
            raise ValueError(f"Skipped: {why}")
        r = _row(plan_id)
    vid = nonai.create(r["title"], r["description"], ",".join(json.loads(r["tags"])), json.loads(r["slides"]), [],
                       r["music"], int(r["per"]), language=r["lang"] or "en", voice=True, hook=True,
                       target=TARGET_SECONDS + 2, style=json.loads(r["style"] or "{}"))
    with db.connect() as c:
        c.execute("UPDATE auto_plan SET status='making', video_id=?, hold='' WHERE id=?", (vid, plan_id))
    return vid


def hold_reason(v: Any) -> str:
    """A made video that should not go out by itself: a picture was left out (missing data)."""
    note = (v["error"] if v else "") or ""
    if "could not be loaded" in note:
        return "A product picture could not be loaded. Check it and press Approve."
    return ""


async def make(plan_id: int, vid: int) -> None:
    await nonai.make(vid)
    v = video.get(vid)
    ok = bool(v) and v["status"] == "ready"
    before = _row(plan_id)
    hold = (hold_reason(v) or (before["hold"] if before else "") or "") if ok else ""
    with db.connect() as c:
        c.execute("UPDATE auto_plan SET status=?, note=?, hold=? WHERE id=?",
                  ("made" if ok else "failed", "" if ok else ((v["error"] if v else "") or "")[:300], hold, plan_id))
    if not ok:
        return   # never posted; the failure shows on the tab and in the Library
    r = _row(plan_id)
    if auto_posting() and not hold:
        try:
            at = approve(vid)
            db.notify("info", f"Auto video made and scheduled: {v['title']} (posts {_local(db.iso(at))})",
                      "/videos/auto#history")
            return
        except ValueError as e:
            hold = str(e)
    db.notify("approval", f"Auto video ready, waiting for your OK: {v['title']} "
                          f"(suggested {_local(r['slot_at'])})" + (f". {hold}" if hold else ""), "/videos/auto")


def _spawn(plan_id: int, vid: int) -> None:
    async def guarded():
        try:
            await make(plan_id, vid)
        except Exception as e:
            log.exception("auto video failed")
            db.log("error", f"Auto video failed: {e}")
    t = asyncio.create_task(guarded())
    _bg.add(t)
    t.add_done_callback(_bg.discard)


SAVE_ONLY = "Made with Run now as Save only: press Approve to post it."


def next_planned() -> dict | None:
    """The next planned video (Run now's box shows its type and language as the defaults)."""
    top_up()
    with db.connect() as c:
        r = c.execute("SELECT * FROM auto_plan WHERE status='planned' ORDER BY slot_at, id LIMIT 1").fetchone()
    return dict(r) if r else None


def run_now(kind: str = "", language: str = "", post: bool = True) -> int:
    """Make the next planned video at once (the button), with the type and language he picked in its box.
    post=False (Save only): it waits for his Approve even in auto-post mode. Returns the Library video id."""
    top_up()
    for _ in range(3):
        with db.connect() as c:
            r = c.execute("SELECT id FROM auto_plan WHERE status='planned' ORDER BY slot_at, id LIMIT 1").fetchone()
        if not r:
            raise ValueError("Nothing planned: no website products with a price and a picture yet")
        try:
            if kind in KINDS and language in lang.LANGS:
                change(r["id"], kind, language)
            vid = start(r["id"])
        except ValueError:
            top_up()
            continue
        if not post:
            with db.connect() as c:
                c.execute("UPDATE auto_plan SET hold=? WHERE id=?", (SAVE_ONLY, r["id"]))
        db.log("video", "Auto Non-AI: making the next planned video now (Run now)")
        _spawn(r["id"], vid)
        top_up()
        return vid
    raise ValueError("The next planned videos had missing product data and were skipped")


def auto_posting() -> bool:
    """Made videos go on the YouTube schedule by themselves (not paused, not approve-first)."""
    return bool(db.get_setting("auto_post")) and not db.get_setting("auto_paused")


def _auto_video_ids() -> set[int]:
    with db.connect() as c:
        return {r["video_id"] for r in c.execute("SELECT video_id FROM auto_plan WHERE video_id IS NOT NULL")}


def waiting_ok() -> list[dict]:
    """Auto videos that are made and not on the schedule yet (not scheduled, posted or removed)."""
    with db.connect() as c:
        rows = c.execute(
            "SELECT a.*, v.status AS vstatus FROM auto_plan a JOIN videos v ON v.id=a.video_id "
            "WHERE a.status='made' AND v.status='ready' AND NOT EXISTS (SELECT 1 FROM video_posts p WHERE "
            "p.video_id=a.video_id AND p.platform='youtube' AND p.status IN ('scheduled','posting','posted')) "
            "ORDER BY a.slot_at").fetchall()
    return [dict(r) for r in rows]


def unschedule_waiting() -> int:
    """Pause: auto posts on the schedule that have not gone out yet come off it (they wait again)."""
    ids = _auto_video_ids()
    if not ids:
        return 0
    with db.connect() as c:
        return c.execute(f"UPDATE video_posts SET status='cancelled' WHERE platform='youtube' AND status='scheduled' "
                         f"AND video_id IN ({','.join('?' * len(ids))})", tuple(ids)).rowcount


def sync_status() -> None:
    """Rows left on 'making' after a restart (nonai.pending makes the video again): follow the video's state."""
    with db.connect() as c:
        rows = c.execute("SELECT a.id, v.status, v.error FROM auto_plan a LEFT JOIN videos v ON v.id=a.video_id "
                         "WHERE a.status='making'").fetchall()
        for r in rows:
            if r["status"] in ("ready", "published"):
                c.execute("UPDATE auto_plan SET status='made', hold=? WHERE id=?", (hold_reason(r), r["id"]))
            elif r["status"] in (None, "failed", "rejected"):
                c.execute("UPDATE auto_plan SET status='failed', note=? WHERE id=?",
                          ((r["error"] or "Video removed")[:300], r["id"]))


def schedule_waiting() -> int:
    """Auto-post mode: put every made, not held video on the schedule (also ones made in approve-first mode)."""
    n = 0
    for w in waiting_ok():
        if w.get("hold"):
            continue
        try:
            approve(w["video_id"])
            n += 1
        except ValueError:
            continue
    return n


def _made_today(now: datetime) -> int:
    day0 = datetime.combine(now.date(), dtime(0, 0), config.TZ)
    with db.connect() as c:
        return c.execute("SELECT COUNT(*) FROM auto_plan WHERE video_id IS NOT NULL AND status!='skipped' AND "
                         "slot_at>=? AND slot_at<?", (db.iso(day0.astimezone(timezone.utc)),
                                                      db.iso((day0 + timedelta(days=1)).astimezone(timezone.utc)))
                         ).fetchone()[0]


def clean_and_replan(note: str = "Cleaned: planned again with the current rules") -> dict:
    """Start the upcoming auto videos again (Saurabh, 21 Dec 2026, after many rule changes in one day).
    Nothing already on YouTube or being uploaded is touched. Auto posts still waiting on our schedule are
    cancelled (videos go to YouTube only at their post time, so YouTube holds none of them yet), their made
    videos are removed from the Library, planned ones are dropped, and the plan is made again; the minute loop
    then makes today's and tomorrow's videos with the current look, languages, prices and wording."""
    counts = {"posts": 0, "videos": 0, "planned": 0}
    with db.connect() as c:
        rows = c.execute(
            "SELECT a.id, a.status, a.video_id, v.status AS vstatus FROM auto_plan a LEFT JOIN videos v "
            "ON v.id=a.video_id WHERE a.status IN ('planned','making','made','failed')").fetchall()
        for r in rows:
            vid = r["video_id"]
            if vid:
                live = c.execute("SELECT 1 FROM video_posts WHERE video_id=? AND platform='youtube' AND status IN "
                                 "('posting','posted')", (vid,)).fetchone()
                if live or r["vstatus"] == "published":
                    continue   # already on YouTube (or going up right now): left alone
                counts["posts"] += c.execute("UPDATE video_posts SET status='cancelled' WHERE video_id=? AND "
                                             "status IN ('scheduled','failed')", (vid,)).rowcount
                if r["vstatus"] in ("ready", "making", "failed"):
                    c.execute("UPDATE videos SET status='rejected', error=?, updated_at=? WHERE id=?",
                              (note[:200], db.iso(), vid))
                    counts["videos"] += 1
            elif r["status"] == "planned":
                counts["planned"] += 1
            c.execute("UPDATE auto_plan SET status='skipped', note=? WHERE id=?", (note[:300], r["id"]))
    db.set_setting("auto_full_day", "")
    top_up()
    db.log("video", f"Auto videos cleaned and planned again: {counts['posts']} scheduled post(s) cancelled, "
                    f"{counts['videos']} made video(s) removed, {counts['planned']} planned dropped")
    db.notify("info", f"Auto video plan cleaned and made again ({counts['posts']} scheduled post(s) cancelled, "
                      f"{counts['videos']} video(s) removed). Today's and tomorrow's videos are being made now.",
              "/videos/auto")
    return counts


async def tick() -> None:
    """Every minute: keep the plan filled, drop missed slots, make today's videos after the make time, and in
    auto-post mode put made videos on the schedule."""
    sync_status()
    if not db.get_setting("auto_clean_21dec"):   # his ask (21 Dec 2026): clean the plan once after the changes
        db.set_setting("auto_clean_21dec", True)
        clean_and_replan()
    if not db.get_setting("auto_variety_31dec"):   # his ask (31 Dec 2026): waiting videos again in the new style
        db.set_setting("auto_variety_31dec", True)
        if str(db.get_setting("auto_kinds")).replace(" ", "") == "showcase,cross,showcase,cross":
            db.set_setting("auto_kinds", ", ".join([MIX] * 4))     # the old standard, not a choice of his
        clean_and_replan("Made again in the new style (more variety)")
    if not db.get_setting("auto_cellfmt_fix"):   # planned before the cell format fix: plan those again (not made ones)
        db.set_setting("auto_cellfmt_fix", True)
        with db.connect() as c:
            c.execute("UPDATE auto_plan SET status='skipped', note='Planned again (cell format fix)' WHERE "
                      "status='planned'")   # all planned ones, so the plan has no gaps
        top_up()
    s = db.all_settings()
    if not s.get("auto_on") or s.get("kill_switch") or s.get("auto_paused"):
        return
    top_up()
    if s.get("auto_post"):
        schedule_waiting()
    now = datetime.now(config.TZ)
    today0 = datetime.combine(now.date(), dtime(0, 0), config.TZ)
    with db.connect() as c:   # planned for a day that has gone: never made (server off, or waiting limit)
        n = c.execute("UPDATE auto_plan SET status='skipped', note='Day passed before it was made' "
                      "WHERE status='planned' AND slot_at<?", (db.iso(today0.astimezone(timezone.utc)),)).rowcount
    if n:
        top_up()
    mt = _clock(str(s.get("auto_make_time") or "07:00")) or (7, 0)
    if (now.hour, now.minute) < mt:
        return
    with db.connect() as c:   # today's and tomorrow's: tomorrow's are made (and scheduled) a day ahead
        rows = [dict(r) for r in c.execute(
            "SELECT id, slot_at FROM auto_plan WHERE status='planned' AND slot_at>=? AND slot_at<? ORDER BY slot_at",
            (db.iso(today0.astimezone(timezone.utc)), db.iso(_end_of_tomorrow().astimezone(timezone.utc))))]
    if not rows:
        return
    due, over, per_day = [], [], {}
    for r in rows:   # the daily limit counts each day on its own
        day = datetime.fromisoformat(r["slot_at"]).astimezone(config.TZ)
        if day.date() not in per_day:
            per_day[day.date()] = _made_today(day)
        if per_day[day.date()] >= daily_cap():
            over.append(r["id"])
            continue
        per_day[day.date()] += 1
        due.append(r["id"])
    if over:
        with db.connect() as c:
            c.execute(f"UPDATE auto_plan SET status='skipped', note='Daily limit reached' WHERE id IN "
                      f"({','.join('?' * len(over))})", over)
        top_up()
    if not due:
        return
    limit = int(s.get("auto_max_waiting") or 8)
    room = limit - len(waiting_ok())
    if room <= 0:
        if db.get_setting("auto_full_day") != now.date().isoformat():
            db.set_setting("auto_full_day", now.date().isoformat())
            db.notify("approval", f"{limit} auto videos are waiting for your OK, so no new ones were made today. "
                                  "Approve or remove some.", "/videos/auto")
        return
    made = 0
    for pid in due[:room]:
        try:
            vid = start(pid)
        except Exception as e:
            with db.connect() as c:
                c.execute("UPDATE auto_plan SET status='failed', note=? WHERE id=? AND status!='skipped'",
                          (str(e)[:300], pid))
            continue
        _spawn(pid, vid)
        made += 1
    db.log("video", f"Auto Non-AI: making {made} video(s) for today and tomorrow")
    top_up()


# ---------- approve / schedule ----------

def daily_cap() -> int:
    try:
        return max(1, min(8, int(db.get_setting("auto_daily_cap") or 4)))
    except (TypeError, ValueError):
        return 4


def _local(ts: str) -> str:
    return datetime.fromisoformat(ts).astimezone(config.TZ).strftime("%d %b %H:%M IST")


def _taken() -> list[datetime]:
    with db.connect() as c:
        return [datetime.fromisoformat(r["post_at"]) for r in c.execute(
            "SELECT post_at FROM video_posts WHERE platform='youtube' AND status IN ('scheduled','posting')")]


def _auto_posts_per_day() -> dict:
    """IST day -> auto videos posted or on the schedule that day (for the daily limit)."""
    ids = _auto_video_ids()
    out: dict = {}
    if not ids:
        return out
    with db.connect() as c:
        for r in c.execute(f"SELECT post_at FROM video_posts WHERE platform='youtube' AND status IN "
                           f"('scheduled','posting','posted') AND video_id IN ({','.join('?' * len(ids))})",
                           tuple(ids)):
            d = datetime.fromisoformat(r["post_at"]).astimezone(config.TZ).date()
            out[d] = out.get(d, 0) + 1
    return out


def post_time(slot_at: str) -> datetime:
    """The suggested slot when it is still ahead (10 minutes or more), free and its day is under the daily limit,
    else the next such slot."""
    taken = _taken()
    per_day, cap = _auto_posts_per_day(), daily_cap()
    ok = lambda t: (all(abs((t - x).total_seconds()) > 30 * 60 for x in taken)
                    and per_day.get(t.astimezone(config.TZ).date(), 0) < cap)
    want = datetime.fromisoformat(slot_at)
    soon = db.now() + timedelta(minutes=10)
    if want >= soon and ok(want):
        return want
    if want < soon and want.astimezone(config.TZ).date() == soon.astimezone(config.TZ).date() and ok(soon):
        return soon   # made a little late for its slot today: post in 10 minutes rather than push the plan on
    for t in _slot_times(max(soon, want), 60):
        if ok(t):
            return t
    for t in _slot_times(soon, 60):
        if ok(t):
            return t
    return soon


def approve(vid: int) -> datetime:
    with db.connect() as c:
        r = c.execute("SELECT * FROM auto_plan WHERE video_id=?", (vid,)).fetchone()
    if not r:
        raise ValueError("Not an auto video")
    if vid not in {w["video_id"] for w in waiting_ok()}:
        raise ValueError("This video is already scheduled, posted or removed")
    at = post_time(r["slot_at"])
    studio.add_post(vid, "youtube", at.astimezone(config.TZ).strftime("%Y-%m-%dT%H:%M"))
    with db.connect() as c:
        c.execute("UPDATE auto_plan SET hold='' WHERE id=?", (r["id"],))
    return at


def approve_all() -> int:
    n = 0
    for w in waiting_ok():
        try:
            approve(w["video_id"])
            n += 1
        except ValueError:
            continue
    return n


def plan_for(vid: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM auto_plan WHERE video_id=?", (vid,)).fetchone()
    return dict(r) if r else None


def waiting_ids() -> dict[int, str]:
    """Library: video id -> suggested post time text, for the Approve button."""
    return {w["video_id"]: _local(post_time(w["slot_at"]).isoformat()) for w in waiting_ok()}


# ---------- the tab ----------

def _names(ids: list[str]) -> dict[str, dict]:
    if not ids:
        return {}
    with db.connect() as c:
        rows = c.execute(f"SELECT * FROM products WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    out = {}
    for r in rows:
        pic = library.zoho_image_url(r)
        out[r["id"]] = {"name": nice_name(r["name"]), "category": r["category"],
                        "thumb": library.thumb_url(r["id"], pic) if pic else "", "link": library.product_link(r)}
    return out


def _state(r: dict) -> tuple[str, str]:
    """(css class, words) for one coming-up video."""
    post = r.get("post") or {}
    if r["status"] == "planned":
        return "planned", "Planned (made a day ahead, then posted by itself)"
    if r["status"] == "making":
        return "making", "Being made now"
    if r["status"] == "failed":
        return "failed", "Failed, will not post: " + (r.get("note") or r.get("verror") or "")[:120]
    if r.get("vstatus") == "published" or post.get("status") == "posted":
        return "posted", "On YouTube"
    if post.get("status") == "posting":
        return "posted", "Uploading to YouTube now"
    if post.get("status") == "scheduled":
        return "scheduled", "Made · posts on YouTube " + _local(post["post_at"]) + " by itself"
    if post.get("status") == "failed":
        return "failed", "YouTube post failed: " + (post.get("result") or "")[:120]
    if r.get("waiting"):
        return "held", "Made · waiting for your Approve" + (f": {r['hold']}" if r.get("hold") else "")
    return "made", "Made"


def view() -> dict[str, Any]:
    top_up()
    with db.connect() as c:
        today0 = datetime.combine(datetime.now(config.TZ).date(), dtime(0, 0), config.TZ)
        # coming up: everything from today on that is not skipped (planned, being made, made, scheduled, posted)
        nxt = [dict(r) for r in c.execute(
            "SELECT a.*, v.status AS vstatus, v.youtube_id, v.error AS verror FROM auto_plan a LEFT JOIN videos v "
            "ON v.id=a.video_id WHERE a.status!='skipped' AND a.slot_at>=? ORDER BY a.slot_at, a.id LIMIT ?",
            (db.iso(today0.astimezone(timezone.utc)), PLAN_AHEAD + 3 * len(slots())))]
        hist = [dict(r) for r in c.execute(
            "SELECT a.*, v.status AS vstatus, v.youtube_id, v.error AS verror FROM auto_plan a LEFT JOIN videos v "
            "ON v.id=a.video_id WHERE a.status!='planned' ORDER BY a.id DESC LIMIT 40")]
        posts = {}
        for p in c.execute("SELECT * FROM video_posts WHERE platform='youtube' AND status!='cancelled' ORDER BY id"):
            posts[p["video_id"]] = dict(p)
    ids = sorted({i for r in nxt + hist for i in json.loads(r["product_ids"])})
    names = _names(ids)
    track_names = {k: label for k, label, _ in nonai.TRACKS}
    for r in nxt + hist:
        r["products"] = [names.get(i, {"name": "(product removed)", "category": "", "thumb": "", "link": ""})
                         for i in json.loads(r["product_ids"])]
        r["kind_label"] = KINDS.get(r["kind"], r["kind"])
        r["music_label"] = track_names.get(r["music"], r["music"])
        r["lang_name"] = lang.name(r.get("lang") or "en")
        r["opening_label"] = (r.get("opening") or "").capitalize()
        r["look_label"] = looks.LOOKS[r["look"]].name if r.get("look") in looks.LOOKS else ""
        r["seconds"] = total_seconds(json.loads(r["slides"]), int(r["per"]))
        r["post"] = posts.get(r.get("video_id"))
        slides = json.loads(r["slides"])
        r["shows"] = [{"lines": [x for x in (sl.get("lines") or []) if x], "price": sl.get("price") or "",
                       "premium": bool(sl.get("premium"))} for sl in slides]
    waiting = {w["video_id"] for w in waiting_ok()}
    for r in hist + nxt:
        r["waiting"] = r.get("video_id") in waiting
    for r in nxt:
        r["state"] = _state(r)
    s = db.all_settings()
    held = sum(1 for r in hist if r["waiting"] and r.get("hold"))
    planned = [r for r in nxt if r["status"] == "planned"]
    first = planned[0] if planned else {}
    return {"next": nxt, "history": hist, "waiting": len(waiting), "held": held, "on": bool(s.get("auto_on")),
            "run_kind": first.get("kind") or "showcase", "run_lang": first.get("lang") or "en",
            "run_when": first.get("slot_at") or "",
            "auto_post": bool(s.get("auto_post")), "paused": bool(s.get("auto_paused")), "daily_cap": daily_cap(),
            "premium_words": s.get("auto_premium_words") or "",
            "slots": ", ".join(f"{h:02d}:{m:02d}" for h, m in slots()),
            "slot_kinds": [(f"{h:02d}:{m:02d}", kinds()[i % len(kinds())], lang_slots()[i % len(lang_slots())])
                           for i, (h, m) in enumerate(slots())],
            "langs": lang.choices(), "regional": regional(), "rotate": lang.ROTATE,
            "make_time": s.get("auto_make_time") or "07:00", "cooldown": s.get("auto_cooldown_days"),
            "max_waiting": s.get("auto_max_waiting"), "kind_names": KINDS, "kind_help": KIND_HELP,
            "products": len(_products())}
