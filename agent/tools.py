"""Tools the agent can use. Each returns plain data that Claude reads."""
from __future__ import annotations

import json
import re
from typing import Any

from . import db
from .core import Context, Tool

from . import library


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or list(props), "additionalProperties": False}


# ---------- search helpers ----------

STOP = {"the", "and", "for", "price", "rate", "need", "want", "have", "you", "do", "is", "of", "me", "pls", "please",
        "kya", "hai", "ka", "ki", "ke", "chahiye", "what", "how", "much", "pcs", "piece", "hi", "hello", "a", "an",
        "in", "on", "to", "with", "mujhe", "ko", "se", "aur", "or", "any", "your", "available", "bhai", "sir", "ji"}


SYNONYMS = {"nickle": "nickel", "nikel": "nickel", "nicle": "nickel", "plain": "plated", "coated": "plated",
            "honeycomb": "honey", "zigzag": "zig", "bms": "bms", "busbar": "busbar", "holders": "holder"}
STOP |= {"sku", "skus", "type", "types", "variant", "variants", "kind", "kinds", "what", "which", "are", "all",
         "list", "show", "send", "tell", "about", "option", "options", "ok", "okay", "rate", "rates", "mm", "mtr"}


THICKNESS = {"10", "12", "15", "20", "25", "30"}


def _norm_token(w: str) -> list[str]:
    """'.15mm' -> 0.15, '8x0.15' -> 8 and 0.15, '15 mm' -> 0.15 (and 15)."""
    out = []
    for part in re.split(r"[x*×]", w.strip(".")):
        part = re.sub(r"(mm|kg|pcs)$", "", part.strip("."))
        if not part:
            continue
        if re.fullmatch(r"\.\d+", part):
            out.append("0" + part)
        elif part in THICKNESS:
            out += ["0." + part, part]
        else:
            out.append(part)
    return out


def words(s: str) -> set[str]:
    out = set()
    for raw in re.findall(r"\.?[a-z0-9.*×]+", (s or "").lower()):
        for w in _norm_token(raw):
            w = SYNONYMS.get(w, w)
            if (len(w) < 2 and not w.isdigit()) or w in STOP:
                continue
            out.add(w[:-1] if w.endswith("s") and len(w) > 3 and not w[:-1].isdigit() else w)
    return out


def _num(v: Any) -> float | None:
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _extras(ids: list[str]) -> dict[str, Any]:
    if not ids:
        return {}
    try:
        return library.extras(ids)
    except Exception:
        return {}


def product_view(p: dict[str, Any], full: bool = False) -> dict[str, Any]:
    lo, hi, st = _num(p.get("min_rate")), _num(p.get("max_rate")), _num(p.get("stock"))
    out: dict[str, Any] = {"id": p["id"], "name": p["name"], "category": p.get("category") or ""}
    if lo:
        out["price"] = f"Rs {lo:g}" + (f"-{hi:g}" if hi and hi != lo else "") + " list price, GST extra as applicable"
    if st is not None:
        out["stock"] = st
    if p.get("unit"):
        out["unit"] = p["unit"]
    link = library.product_link(p)
    if link:
        out["link"] = link
    pics = library.zoho_image_urls(p)
    if pics:
        out["has_store_picture"] = True
        if full and len(pics) > 1:
            out["store_pictures"] = len(pics)
    desc = p.get("description") or ""
    out["details"] = desc if full else desc[:300]
    for key, label in (("sku", "sku"), ("moq", "minimum_order"), ("brand", "brand"), ("hsn", "hsn"),
                       ("category_path", "category_path"), ("price_brackets", "quantity_prices"),
                       ("variants", "variants")):
        val = p.get(key)
        if val in (None, ""):
            continue
        if key == "moq":
            val = f"{float(val):g} {p.get('unit') or ''}".strip()
        if full or key in ("sku", "moq"):
            out[label] = val
    return out


def search_products_rows(query: str, limit: int = 8) -> list[dict[str, Any]]:
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM products WHERE status='active' OR status=''")]
    q = words(query)
    raw = (query or "").lower()
    scored = []
    for r in rows:
        name_w = words(f"{r['name']} {r['category']}")
        score = 3 * len(q & name_w) + len(q & words(r.get("description") or ""))
        # partial matches like "1865" -> "18650", "nickle" stays unmatched but "nick" works
        score += sum(1 for w in q if len(w) >= 4 and any(n.startswith(w) or w.startswith(n) for n in name_w if len(n) >= 4))
        if r["name"].lower() in raw:
            score += 5
        if score:
            scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    return [r for _, r in scored[:limit]]


async def search_products(inp: dict[str, Any], ctx: Context) -> Any:
    rows = search_products_rows(inp["query"], int(inp.get("limit") or 15))
    if not rows:
        return {"found": 0, "hint": "No match. Try other words (e.g. cell size, 'nickel strip', 'BMS 4S') "
                                    "or list_categories."}
    ex = _extras([r["id"] for r in rows])
    out = []
    for r in rows:
        v = product_view(r)
        e = ex.get(r["id"]) or {}
        if e.get("notes"):
            v["arambhika_notes"] = e["notes"]
        if e.get("files"):
            v["files"] = [{"file_id": f["id"], "label": f.get("label", ""), "mime": f.get("mime", "")} for f in e["files"]]
        out.append(v)
    return {"found": len(out), "products": out}


async def get_product(inp: dict[str, Any], ctx: Context) -> Any:
    with db.connect() as c:
        row = c.execute("SELECT * FROM products WHERE id=?", (inp["product_id"],)).fetchone()
    if not row:
        return "No product with that id. Use search_products first."
    v = product_view(dict(row), full=True)
    e = _extras([row["id"]]).get(row["id"]) or {}
    v["arambhika_notes"] = e.get("notes", "")
    v["files"] = [{"file_id": f["id"], "label": f.get("label", ""), "mime": f.get("mime", "")} for f in e.get("files", [])]
    return v


async def list_categories(inp: dict[str, Any], ctx: Context) -> Any:
    with db.connect() as c:
        rows = c.execute("SELECT category, COUNT(*) n FROM products GROUP BY category ORDER BY n DESC").fetchall()
    return {r["category"] or "Other": r["n"] for r in rows}


def kb_rows(active_only: bool = True) -> list[dict[str, Any]]:
    q = "SELECT id,kind,title,body FROM kb" + (" WHERE active=1" if active_only else "") + " ORDER BY id"
    with db.connect() as c:
        return [dict(r) for r in c.execute(q)]


async def search_knowledge(inp: dict[str, Any], ctx: Context) -> Any:
    q = words(inp["query"])
    scored = []
    for r in kb_rows():
        s = 2 * len(q & words(r["title"])) + len(q & words(r["body"]))
        if s:
            scored.append((s, r))
    scored.sort(key=lambda x: -x[0])
    hits = [{"title": r["title"], "answer": r["body"]} for _, r in scored[:6]]
    return {"found": len(hits), "items": hits} if hits else \
        "Nothing saved about this yet. If you need the answer, use ask_saurabh."


async def customer_profile(inp: dict[str, Any], ctx: Context) -> Any:
    c = db.get_contact(ctx.phone) if ctx.phone else None
    if not c:
        return "No saved profile (test chat)."
    with db.connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM messages WHERE phone=? AND direction='in'", (ctx.phone,)).fetchone()[0]
    return {"name": c["name"], "notes": c["notes"] if "notes" in c.keys() else "", "summary": c["summary"],
            "lead_status": c["lead_status"], "lead_score": c["lead_score"], "messages_so_far": n,
            "first_contact": c["created_at"]}


async def save_customer_note(inp: dict[str, Any], ctx: Context) -> Any:
    if not ctx.phone:
        return "Test chat: note not saved."
    note = inp["note"].strip()[:300]
    c = db.get_contact(ctx.phone)
    old = (c["notes"] or "") if c and "notes" in c.keys() else ""
    if note.lower() in old.lower():
        return "Already noted."
    db.update_contact(ctx.phone, notes=(old + "\n- " + note).strip()[-2000:])
    return "Saved."


async def ask_saurabh(inp: dict[str, Any], ctx: Context) -> Any:
    qid = add_question(ctx.phone, inp["question"], inp.get("customer_words", ""), inp.get("why", ""))
    ctx.questions.append(qid)
    return ("Sent to Saurabh. Tell the customer kindly that you are checking this with the team and will "
            "come back shortly. Do not guess the answer. Answer their other questions normally.")


async def send_file(inp: dict[str, Any], ctx: Context) -> Any:
    with db.connect() as c:
        row = c.execute("SELECT * FROM product_files WHERE id=?", (int(inp["file_id"]),)).fetchone()
    if not row:
        return "No file with that id. Use get_product to see files."
    if len(ctx.attachments) >= 3:
        return "Already sending 3 files; that is enough for one reply."
    if any(a.get("file_id") == row["id"] for a in ctx.attachments):
        return "Already added."
    ctx.attachments.append({"file_id": row["id"], "caption": (inp.get("caption") or row["label"] or "")[:900]})
    return f"Will send '{row['label'] or row['original_name']}' after your reply."


async def send_product_picture(inp: dict[str, Any], ctx: Context) -> Any:
    with db.connect() as c:
        row = c.execute("SELECT * FROM products WHERE id=?", (inp["product_id"],)).fetchone()
    if not row:
        return "No product with that id. Use search_products first."
    pics = library.zoho_image_urls(row)
    if not pics:
        return "This product has no store picture. Check its files with get_product."
    n = max(1, min(int(inp.get("picture") or 1), len(pics)))
    url = pics[n - 1]
    if len(ctx.attachments) >= 3:
        return "Already sending 3 attachments; that is enough."
    if any(a.get("link") == url for a in ctx.attachments):
        return "Already sending this picture."
    page = library.product_link(row)
    # The caption always names the product and its own page, so the picture and the link can never disagree.
    caption = f"*{row['name']}*" + (f"\n{page}" if page else "")
    ctx.attachments.append({"link": url, "caption": caption[:900], "product_id": row["id"], "page": page})
    return {"ok": True, "sending": row["name"], "picture": n, "of": len(pics), "link": page,
            "note": "Put this same link in your reply if you mention a link."}


async def recent_videos(inp: dict[str, Any], ctx: Context) -> Any:
    with db.connect() as c:
        rows = c.execute("SELECT product_name,title,status,stats,created_at FROM videos WHERE title!='' "
                         "ORDER BY id DESC LIMIT ?", (int(inp.get("limit") or 15),)).fetchall()
    return [{"product": r["product_name"], "title": r["title"], "status": r["status"],
             "stats": json.loads(r["stats"] or "{}"), "date": r["created_at"][:10]} for r in rows]


async def common_questions(inp: dict[str, Any], ctx: Context) -> Any:
    """What customers asked lately: good topics for videos."""
    with db.connect() as c:
        rows = c.execute("SELECT body FROM messages WHERE direction='in' AND length(body)>8 ORDER BY id DESC LIMIT 60").fetchall()
    return [r["body"][:200] for r in rows]


async def suggest_knowledge(inp: dict[str, Any], ctx: Context) -> Any:
    kid = add_suggestion(inp["title"], inp["answer"], f"agent ({ctx.task})")
    return f"Suggested to Saurabh for approval (#{kid}). It is not used until he approves."


# ---------- questions and suggestions ----------

def init() -> None:
    if (db.get_setting("store_product_url") or "").rstrip("/") in ("https://www.arambhika.com/products", ""):
        db.set_setting("store_product_url", "https://www.arambhika.com/product/")  # the site uses /product/<slug>
    with db.connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT, question TEXT NOT NULL, customer_words TEXT DEFAULT '',
            why TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'open', answer TEXT DEFAULT '', created_at TEXT NOT NULL,
            answered_at TEXT)""")
        cols = {r[1] for r in c.execute("PRAGMA table_info(contacts)")}
        if "notes" not in cols:
            c.execute("ALTER TABLE contacts ADD COLUMN notes TEXT DEFAULT ''")
        pcols = {r[1] for r in c.execute("PRAGMA table_info(products)")}
        if "unit" not in pcols:
            c.execute("ALTER TABLE products ADD COLUMN unit TEXT DEFAULT ''")
        kcols = {r[1] for r in c.execute("PRAGMA table_info(kb)")}
        if "source" not in kcols:
            c.execute("ALTER TABLE kb ADD COLUMN source TEXT DEFAULT ''")
        # The first starter "How to reply" told the agent to keep asking one question at a time; the new
        # instructions cover tone, so switch that starter text (only if Saurabh never edited it).
        c.execute("UPDATE kb SET body=? WHERE kind='tone' AND title='How to reply' AND body LIKE 'Reply like a helpful "
                  "sales person from Arambhika on WhatsApp: short (1-4 lines)%'", (NEW_TONE,))
    ensure_company_details()


NEW_TONE = ("Friendly, quick and useful, like a good sales person on WhatsApp. Show real options and list prices "
            "from the product list first, then ask one question (quantity, cell type, city). Reply in the customer's "
            "language. Never invent prices, stock or delivery dates. Never promise discounts.")

COMPANY_DETAILS = [
    ("What is your website?", "www.arambhika.com (online store with all products, prices and stock)."),
    ("Who are you? / Kaun ho tum?", "Arambhika, Noida (Uttar Pradesh, India). We supply lithium battery pack parts to "
     "battery pack makers, OEMs and traders: nickel strip (pure and nickel-plated, 1P and 2P for 18650, 21700, "
     "32650 cells), battery cells, BMS, busbars, cell holders and related items. YouTube: @Arambhika-Noida."),
]


def ensure_company_details() -> None:
    """Add basic company details once, so the agent can always answer who we are and our website."""
    if db.get_setting("company_details_added"):
        return
    with db.connect() as c:
        for title, body in COMPANY_DETAILS:
            if not c.execute("SELECT 1 FROM kb WHERE title=?", (title,)).fetchone():
                c.execute("INSERT INTO kb(kind,title,body,active,updated_at,source) VALUES('faq',?,?,1,?,?)",
                          (title, body, db.iso(), "starter"))
    db.set_setting("company_details_added", True)


def add_question(phone: str | None, question: str, customer_words: str = "", why: str = "") -> int:
    with db.connect() as c:
        dup = c.execute("SELECT id FROM questions WHERE status='open' AND COALESCE(phone,'')=? AND question=?",
                        (phone or "", question.strip())).fetchone()
        if dup:
            return dup["id"]
        cur = c.execute("INSERT INTO questions(phone,question,customer_words,why,created_at) VALUES(?,?,?,?,?)",
                        (phone, question.strip()[:500], customer_words[:500], why[:300], db.iso()))
        qid = cur.lastrowid
    who = ""
    if phone:
        c2 = db.get_contact(phone)
        who = (c2["name"] if c2 else "") or phone
    db.notify("approval", f"Question for you{' from ' + who if who else ''}: {question[:200]}", f"/questions#q{qid}")
    return qid


def add_suggestion(title: str, body: str, source: str) -> int:
    with db.connect() as c:
        cur = c.execute("INSERT INTO kb(kind,title,body,active,updated_at,source) VALUES('faq',?,?,0,?,?)",
                        (title.strip()[:200], body.strip()[:2000], db.iso(), f"suggested by {source}"))
        return cur.lastrowid


def learn(title: str, body: str, source: str) -> int:
    """Save something Saurabh taught. Used from the next reply."""
    title, body = title.strip()[:200], body.strip()[:2000]
    with db.connect() as c:
        same = c.execute("SELECT id FROM kb WHERE title=? AND kind='faq'", (title,)).fetchone()
        if same:
            c.execute("UPDATE kb SET body=?, active=1, updated_at=?, source=? WHERE id=?", (body, db.iso(), source, same["id"]))
            kid = same["id"]
        else:
            kid = c.execute("INSERT INTO kb(kind,title,body,active,updated_at,source) VALUES('faq',?,?,1,?,?)",
                            (title, body, db.iso(), source)).lastrowid
    db.log("kb", f"Learned: {title[:80]}")
    return kid


# ---------- tool sets ----------

T_SEARCH = Tool("search_products",
                "Search Arambhika's product list (from Zoho): name, category, list price, stock, link, notes and "
                "files we can share. Search once per product the customer mentions.",
                _obj({"query": {"type": "string", "description": "Product words, e.g. '18650 cell', 'nickel strip 0.15', 'BMS 4S'"},
                      "limit": {"type": "integer", "description": "Max results, default 15"}}, ["query"]),
                search_products)
T_PRODUCT = Tool("get_product", "Full details, notes and shareable files of one product.",
                 _obj({"product_id": {"type": "string"}}), get_product)
T_CATS = Tool("list_categories", "Product categories and how many products each has.", _obj({}), list_categories)
T_KB = Tool("search_knowledge",
            "Search what Saurabh has taught: FAQs, policies, delivery, payment, GST, MOQ, company details.",
            _obj({"query": {"type": "string"}}), search_knowledge)
T_PROFILE = Tool("customer_profile", "Saved notes about this customer (city, business, needs) and lead status.",
                 _obj({}), customer_profile)
T_NOTE = Tool("save_customer_note",
              "Remember a useful fact about this customer for next time (city, business type, cells used, monthly quantity, "
              "who they are). One short line.", _obj({"note": {"type": "string"}}), save_customer_note)
T_ASK = Tool("ask_saurabh",
             "Ask Saurabh a question you cannot answer from products or knowledge (custom rates, bulk price, delivery "
             "date, technical detail not listed). His answer goes to the customer and is saved so you know it next time.",
             _obj({"question": {"type": "string", "description": "The question in plain English, complete on its own"},
                   "customer_words": {"type": "string", "description": "What the customer wrote"},
                   "why": {"type": "string", "description": "What is missing"}}, ["question"]),
             ask_saurabh)
T_FILE = Tool("send_file", "Send a product document or photo after your reply: pick the file whose title (label) "
              "matches what the customer asked for (datasheet, test report, size chart...) from the product's files.",
              _obj({"file_id": {"type": "integer"}, "caption": {"type": "string"}}, ["file_id"]), send_file)
T_PIC = Tool("send_product_picture", "Send the product's store picture (when has_store_picture is true) after your "
             "reply. The picture goes with the product name and its own page link as caption. picture: 1 = main "
             "picture (default), 2.. = other store pictures (get_product shows how many).",
             _obj({"product_id": {"type": "string"}, "picture": {"type": "integer"}}, ["product_id"]),
             send_product_picture)
T_VIDEOS = Tool("recent_videos", "Our recent YouTube Shorts with views and likes, newest first. Avoid repeating topics.",
                _obj({"limit": {"type": "integer"}}, []), recent_videos)
T_QUESTIONS = Tool("common_questions", "Recent customer WhatsApp messages: what people ask about.", _obj({}), common_questions)
T_SUGGEST = Tool("suggest_knowledge",
                 "Suggest a new knowledge item (question and answer) for Saurabh to approve. Only facts you saw in "
                 "products, chats or his own replies; never guesses.",
                 _obj({"title": {"type": "string"}, "answer": {"type": "string"}}), suggest_knowledge)

REPLY_SCHEMA = _obj({
    "messages": {"type": "array", "items": {"type": "string"},
                 "description": "Exactly ONE crisp WhatsApp message (a list with one item). Empty only for spam."},
    "language": {"type": "string", "description": "english, hindi or hinglish"},
    "intent": {"type": "string", "enum": ["price", "product_info", "order", "support", "complaint", "greeting",
                                          "spam", "other"]},
    "lead_score": {"type": "integer", "description": "0-100 how likely this person buys soon"},
    "lead_reason": {"type": "string", "description": "One short line why"},
    "needs_human": {"type": "boolean", "description": "True if Saurabh should personally look at this chat"},
    "customer_name": {"type": "string", "description": "Name if the customer gave it, else empty"},
    "summary": {"type": "string", "description": "One line: who they are and what they want"},
    "media_notes": {"type": "string", "description": "If the customer's latest messages had photos, files, "
                    "voice notes or videos: one or two short lines on what they show or say (products, sizes, "
                    "quantities, text you read), so you remember it later. Empty if there were none."},
})
T_REPLY = Tool("reply", "Finish: the WhatsApp reply to send and your notes on this lead. Call exactly once, last.",
               REPLY_SCHEMA, final=True)

SALES_TOOLS = [T_SEARCH, T_PRODUCT, T_CATS, T_KB, T_PROFILE, T_NOTE, T_ASK, T_FILE, T_PIC, T_REPLY]

SCRIPT_SCHEMA = _obj({
    "product_id": {"type": "string", "description": "The product the video is about"},
    "title": {"type": "string", "description": "YouTube Shorts title, max 90 characters, ends with #Shorts"},
    "script": {"type": "string", "description": "What the presenter says: 50-65 words, under 30 seconds. Never more than 66 words."},
    "description": {"type": "string", "description": "YouTube description, 2-4 lines, includes the product link"},
    "tags": {"type": "array", "items": {"type": "string"}, "description": "8-12 search tags"},
})
T_SCRIPT = Tool("video_script", "Finish: the finished Shorts script.", SCRIPT_SCHEMA, final=True)
VIDEO_TOOLS = [T_SEARCH, T_PRODUCT, T_CATS, T_KB, T_VIDEOS, T_QUESTIONS, T_SUGGEST, T_SCRIPT]

T_COMMENT = Tool("comment_reply", "Finish: the public reply to the YouTube comment.",
                 _obj({"reply": {"type": "string", "description": "1-2 friendly lines, no prices"}}), final=True)
COMMENT_TOOLS = [T_SEARCH, T_PRODUCT, T_KB, T_COMMENT]

T_DONE = Tool("done", "Finish the learning review.", _obj({"summary": {"type": "string"}}), final=True)
LEARN_TOOLS = [T_KB, T_SEARCH, T_SUGGEST, T_DONE]


def catalog_text(max_chars: int = 40000) -> str:
    """Every active product, grouped by category: name, list price per unit, in stock or not.

    Goes into the agent's cached prompt, so it always knows the whole range even before searching.
    """
    with db.connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM products WHERE (status='active' OR status='') AND name!='' ORDER BY category, name")]
    lines, cat = [], None
    for r in rows:
        if r["category"] != cat:
            cat = r["category"]
            lines.append(f"\n## {cat or 'Other'}")
        lo = _num(r.get("min_rate"))
        unit = (r.get("unit") or "").lower()
        price = f"Rs {lo:g}" + (f"/{unit}" if unit else "") if lo else "price on request"
        st = _num(r.get("stock"))
        stock = "" if st is None else (" | in stock" if st > 0 else " | out of stock")
        lines.append(f"- {r['name']} | {price}{stock} | id {r['id']}")
    text = "\n".join(lines).strip()
    return text[:max_chars] if text else "(product list not synced yet)"
