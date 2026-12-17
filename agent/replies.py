"""What happens when a WhatsApp message arrives, and when a reply is approved."""
from __future__ import annotations

import asyncio
import logging

from . import auth, brain, core, db, guard, media, tools, whatsapp

log = logging.getLogger("agent.replies")
DEBOUNCE_SECONDS = 6.0  # wait for a burst of messages, then answer them all in one reply
BUBBLE_GAP_SECONDS = 1.5
PRICE_CONFIRM_LINE = "I'll confirm the exact rate with the team and share it shortly. How much quantity do you need?"
SAFE_PRICE_REPLY = PRICE_CONFIRM_LINE  # kept for older imports


async def handle_inbound(msg: whatsapp.Inbound) -> None:
    phone = guard.normalize_phone(msg.phone)
    db.upsert_contact(phone, msg.name)
    mid = db.add_message(phone, "in", msg.text, "received", "customer", wa_id=msg.wa_id, kind=msg.kind)
    if mid is None:
        return  # duplicate delivery
    if msg.kind == "reaction":
        db.log("whatsapp", f"{phone} reacted {msg.text.removeprefix('[reaction]').strip()} to a message")
        return  # a thumbs-up on our message needs no answer
    if auth.is_reset_request(msg.text) and phone == auth.owner_phone():
        await send_reset_code(phone)
        return
    db.log("whatsapp", f"From {phone}: {msg.text[:200]}")
    await whatsapp.mark_read(msg.wa_id)
    if msg.media:
        meta = await media.save_inbound(mid, msg.media)
        rec = meta.get("media") or {}
        if rec.get("error") or rec.get("transcript_error"):
            what = "voice note" if rec.get("voice") else rec.get("kind", "file")
            db.notify("info", f"{msg.name or phone} sent a {what} the agent could not fully read. Please check it.",
                      f"/chats/{phone}#m{mid}")

    if guard.is_stop(msg.text):
        db.update_contact(phone, opted_out=1)
        db.log("whatsapp", f"{phone} opted out (STOP)")
        db.notify("info", f"{phone} sent STOP and will get no more messages", f"/chats/{phone}")
        return

    contact = db.get_contact(phone)
    if contact["opted_out"]:
        db.update_contact(phone, opted_out=0)  # they wrote again, so they want to talk
        db.log("whatsapp", f"{phone} wrote again after STOP; opt-out cleared")
    if contact["takeover"]:
        db.log("guard", f"{phone} wrote but you took over this chat, so the agent stayed quiet")
        db.notify("info", f"New message from {contact['name'] or phone} (you are handling this chat)", f"/chats/{phone}")
        return

    await asyncio.sleep(DEBOUNCE_SECONDS)
    if db.latest_inbound_id(phone) != mid:
        return  # a newer message arrived; that one will answer everything
    if msg.kind == "unsupported" and already_asked_to_resend(phone):
        db.log("agent", f"{phone} sent another message WhatsApp does not pass on; already asked them once, staying quiet")
        return
    await respond(phone)


def already_asked_to_resend(phone: str) -> bool:
    """The customer keeps sending messages WhatsApp won't hand over (view-once, polls...). We asked them once to
    resend or type it; asking again after every one just spams them, so stay quiet until they write something."""
    rows = db.history(phone, 40)
    burst_start = max((i for i, m in enumerate(rows) if m["direction"] == "out" and m["status"] == "sent"), default=-1)
    if burst_start < 0 or any(m["kind"] != "unsupported" for m in rows[burst_start + 1:] if m["direction"] == "in"):
        return False
    before = [m for m in rows[:burst_start] if m["direction"] == "in"]
    return bool(before) and before[-1]["kind"] == "unsupported"


async def send_reset_code(phone: str) -> None:
    """The owner forgot the dashboard password and sent RESET from their own WhatsApp."""
    code = auth.new_reset_code()
    if code is None:
        db.log("security", "Password reset asked again within a minute; no new code sent")
        return
    text = (f"Arambhika dashboard reset code: *{code}*\n\nIt works once, for 15 minutes. "
            "Open the dashboard, tap 'Forgot password?', type this code and your new password.\n"
            "If you did not ask for this, ignore it.")
    ok, _, err = await whatsapp.send_text(phone, text)
    if ok and not db.get_setting("owner_phone"):
        db.set_setting("owner_phone", phone)  # remember it, so RESET keeps working after more test numbers are added
    db.add_message(phone, "out", "Dashboard reset code sent (hidden here)", "sent" if ok else "failed", "system")
    db.log("security", "Password reset code sent to the owner's WhatsApp" if ok
           else f"Could not send password reset code: {err}")


import re as _re

_MD_LINK = _re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def whatsapp_format(text: str) -> str:
    """Turn Markdown-ish model text into clean WhatsApp text: *bold*, • bullets, bare links on their own line."""
    t = (text or "").replace("\r", "")
    t = _MD_LINK.sub(lambda m: f"{m.group(1)}:\n{m.group(2)}", t)       # [name](url) -> name:\nurl
    t = _re.sub(r"<(https?://[^>\s]+)>", r"\1", t)                     # <url> -> url
    t = _re.sub(r"\*\*(.+?)\*\*", r"*\1*", t)                              # **bold** -> *bold*
    t = _re.sub(r"__(.+?)__", r"*\1*", t)
    t = _re.sub(r"(?m)^\s{0,3}#{1,6}\s*(.+)$", r"*\1*", t)               # headings -> bold line
    t = _re.sub(r"(?m)^\s*[-*•]\s+", "• ", t)                           # bullets
    t = _re.sub(r"(?m)^\s*\d+[.)]\s+", "• ", t)                          # numbered lists
    t = _re.sub(r"(?m)^\|.*\|\s*$", lambda m: m.group(0).strip("| ").replace(" | ", " - "), t)  # table rows
    t = _re.sub(r"(?m)^[-: |]{3,}$\n?", "", t)                            # table separators
    t = _re.sub(r"\*{2,}", "*", t)
    t = _re.sub(r"[ \t]+\n", "\n", t)
    t = _re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


_SITE_LINK = _re.compile(r"https?://(?:www\.)?arambhika\.com(/[^\s)\]>*,]*)?", _re.I)


def fix_links(text: str, attachments: list[dict] | None = None) -> tuple[str, list[str]]:
    """Make every arambhika.com product link in a reply a real one from Zoho.

    A /product/ link that is not a real product page is swapped for the page of the product whose picture is
    being sent, or the closest real product page by name; if none fits, for the home page (the picture's own
    caption always carries its page link). Returns (text, what was changed).
    """
    import difflib
    from . import library
    with db.connect() as c:
        rows = c.execute("SELECT url, visible FROM products WHERE url!=''").fetchall()
    real = {library.product_link(r).rstrip("/").lower(): library.product_link(r) for r in rows if library.product_link(r)}
    slugs = {u.rsplit("/", 1)[-1]: u for u in real.values()}
    pages = [a.get("page") for a in attachments or [] if a.get("page")]
    changes: list[str] = []

    def swap(m: _re.Match) -> str:
        url = m.group(0).rstrip(".")
        tail = m.group(0)[len(url):]
        path = (m.group(1) or "").rstrip(".")
        if not path.lower().startswith("/product/"):
            return m.group(0)
        if url.rstrip("/").lower() in real:
            return real[url.rstrip("/").lower()] + tail
        slug = path.split("/")[2] if len(path.split("/")) > 2 else ""
        if len(pages) == 1:
            new = pages[0]
        else:
            close = difflib.get_close_matches(slug.lower(), list(slugs), n=1, cutoff=0.85)
            new = slugs[close[0]] if close else "https://www.arambhika.com"
        changes.append(f"{url} -> {new}")
        return new + tail

    return _SITE_LINK.sub(swap, text or ""), changes


FILE_WORDS = ("photo", "pic", "image", "tasveer", "foto", "datasheet", "data sheet", "pdf", "file", "catalog",
              "catalogue", "brochure", "spec sheet", "video", "फोटो", "तस्वीर")


def asked_for_file(text: str) -> bool:
    t = (text or "").lower()
    return any(w in t for w in FILE_WORDS)


def strip_unverified_prices(bubbles: list[str]) -> tuple[list[str], list[str]]:
    """Drop only the lines that quote a price not in Zoho or the knowledge base. Returns (bubbles, removed prices)."""
    out, removed = [], []
    for b in bubbles:
        keep = []
        for line in b.split("\n"):
            bad = brain.unverified_prices(line)
            if bad:
                removed += bad
            else:
                keep.append(line)
        text = "\n".join(keep).strip()
        if text:
            out.append(text)
    if removed:
        out.append(PRICE_CONFIRM_LINE)
    return out, removed


async def respond(phone: str) -> None:
    s = db.all_settings()
    contact = db.get_contact(phone)
    try:
        result = await brain.draft_reply(phone)
    except core.BudgetExceeded as e:
        db.log("error", str(e))
        db.notify("alert", f"{contact['name'] or phone} wrote, but no reply was drafted: {e}", f"/chats/{phone}")
        return
    except Exception as e:
        log.exception("draft failed")
        db.log("error", f"Reply for {phone} failed: {e}")
        db.notify("alert", f"Could not draft a reply for {contact['name'] or phone}: {e}", f"/chats/{phone}")
        return

    db.log("agent", f"Reply for {phone}: {len(result.get('messages') or [])} message(s), "
                    f"{result.get('usage', {}).get('steps', '?')} step(s), ${result.get('usage', {}).get('usd', 0)}; "
                    f"looked up: {', '.join(t.split('(')[0] for t in result.get('trace') or []) or 'nothing'}; "
                    f"reply: {(result.get('reply') or '')[:160]}")
    remember_media_notes(phone, result.get("media_notes") or "")
    fields = {"lead_score": result["lead_score"], "lead_reason": result["lead_reason"], "summary": result["summary"]}
    if result.get("customer_name") and not contact["name"]:
        fields["name"] = result["customer_name"]
    db.update_contact(phone, **fields)
    who = fields.get("name") or contact["name"] or phone
    if result["lead_score"] >= int(s["hot_lead_score"]) and contact["lead_score"] < int(s["hot_lead_score"]):
        db.notify("lead", f"Hot lead ({result['lead_score']}): {who}. {result['summary']}", f"/chats/{phone}")
    if result["needs_human"]:
        db.notify("alert", f"{who} needs you: {result['summary']}", f"/chats/{phone}")

    bubbles = list(result.get("messages") or ([result["reply"]] if result.get("reply") else []))
    if not bubbles:
        if result.get("intent") == "spam":
            db.log("agent", f"No reply to {phone}: looks like spam")
            return
        db.log("error", f"Agent returned no reply for {phone}; nothing sent")
        db.notify("alert", f"The agent had no reply for {who}. Please answer by hand.", f"/chats/{phone}")
        return

    meta = {k: result.get(k) for k in ("intent", "lead_score", "needs_human", "usage", "trace")}
    bubbles, removed = strip_unverified_prices(bubbles)
    if removed:
        # Never quote a price that is not in Zoho or the knowledge base.
        db.add_message(phone, "out", result["reply"], "rejected", "agent",
                       meta={**meta, "hold_reason": f"price not in Zoho: {', '.join(removed)}"})
        tools.add_question(phone, f"Customer asked about price; agent wanted to quote {', '.join(removed)} "
                                  "which is not in Zoho. What rate should we give?", result["reply"][:400])
        db.notify("alert", f"{who}: removed unverified price {', '.join(removed)} from the reply.", f"/chats/{phone}")

    # Saurabh wants exactly one message per reply: join anything the model split.
    bubbles = [b.strip() for b in bubbles if b and b.strip()]
    if len(bubbles) > 1:
        bubbles = ["\n\n".join(bubbles)]
    bubbles = [whatsapp_format(b) for b in bubbles]
    files = (result.get("attachments") or [])[:1]  # at most one photo or file, only when asked for
    if files and not asked_for_file(db.latest_inbound_text(phone)):
        files = []
    fixed = []
    for n, b in enumerate(bubbles):
        bubbles[n], ch = fix_links(b, files if n == len(bubbles) - 1 else [])
        fixed += ch
    if fixed:
        db.log("agent", f"Fixed links in reply to {phone}: {'; '.join(fixed)[:400]}")
    allowed, reason = guard.can_send(phone)
    ids = [db.add_message(phone, "out", b, "pending", "agent", meta={**meta, "hold_reason": reason, "part": n})
           for n, b in enumerate(bubbles)]
    if not allowed:
        db.log("guard", f"Reply to {phone} not sent: {reason}")
        db.notify("approval", f"Reply to {who} not sent ({reason}). Send it by hand if you want.", f"/chats/{phone}#m{ids[0]}")
        return
    for n, mid in enumerate(ids):
        if n:
            await asyncio.sleep(BUBBLE_GAP_SECONDS)
        ok, info = await send(mid, continuation=n > 0)
        if not ok:
            db.notify("alert", f"Reply to {who} was not sent: {info}", f"/chats/{phone}")
            return
    for f in files:
        if f.get("file_id"):
            await send_file(phone, f["file_id"], f.get("caption", ""))
        elif f.get("link"):
            await send_picture_link(phone, f["link"], f.get("caption", ""))


def remember_media_notes(phone: str, notes: str) -> None:
    """Keep what the agent saw in the customer's latest photos/files, so later replies need not see them again."""
    notes = notes.strip()
    if not notes:
        return
    import json
    for m in reversed(db.history(phone, 30)):
        if m["direction"] == "out" and m["status"] == "sent":
            break
        meta = json.loads(m["meta"] or "{}")
        if m["direction"] == "in" and meta.get("media") and not meta.get("seen"):
            meta["seen"] = notes[:600]
            db.update_message(m["id"], meta=json.dumps(meta))


async def send_file(phone: str, file_id: int, caption: str = "", *, manual: bool = False) -> tuple[bool, str]:
    """Send a product photo or document from the Knowledge base on WhatsApp."""
    allowed, reason = guard.can_send(phone, manual=manual)
    if not allowed:
        return False, reason
    with db.connect() as c:
        row = c.execute("SELECT * FROM product_files WHERE id=?", (file_id,)).fetchone()
    if not row:
        return False, "file not found"
    try:
        from . import library  # type: ignore
        ok, wa_id, err = await whatsapp.send_media(phone, library.file_path(row), row["mime"], caption,
                                                   row["original_name"])
    except Exception as e:
        ok, wa_id, err = False, "", str(e)
    label = f"[file] {row['label'] or row['original_name']}" + (f"\n{caption}" if caption else "")
    db.add_message(phone, "out", label, "sent" if ok else "failed", "saurabh" if manual else "agent",
                   wa_id=wa_id or None, kind="file", meta={"file_id": file_id})
    if not ok:
        db.log("error", f"File to {phone} failed: {err}")
        return False, err
    db.log("whatsapp", f"Sent file {file_id} to {phone}")
    return True, "sent"


async def send_picture_link(phone: str, url: str, caption: str = "") -> tuple[bool, str]:
    allowed, reason = guard.can_send(phone)
    if not allowed:
        return False, reason
    ok, wa_id, err = await whatsapp.send_image_link(phone, url, caption)
    db.add_message(phone, "out", "[picture]" + (f" {caption}" if caption else ""), "sent" if ok else "failed", "agent",
                   wa_id=wa_id or None, kind="file", meta={"link": url, "error": err})
    if not ok:
        db.log("error", f"Picture to {phone} failed: {err}")
    return ok, err or "sent"


async def send(mid: int, *, manual: bool = False, edited_text: str | None = None,
               continuation: bool = False) -> tuple[bool, str]:
    m = db.get_message(mid)
    if m is None or m["direction"] != "out" or m["status"] not in ("pending", "failed", "blocked"):
        return False, "message is not waiting to be sent"
    text = (edited_text or m["body"]).strip()
    allowed, reason = guard.can_send(m["phone"], manual=manual, continuation=continuation)
    if not allowed:
        db.update_message(mid, status="blocked", error=reason, body=text)
        db.log("guard", f"Blocked reply to {m['phone']}: {reason}")
        return False, reason
    ok, wa_id, err = await whatsapp.send_text(m["phone"], text)
    if ok:
        db.update_message(mid, status="sent", wa_id=wa_id or None, body=text, error="")
        db.log("whatsapp", f"Sent to {m['phone']}: {text[:200]}")
        return True, "sent"
    db.update_message(mid, status="failed", error=err, body=text)
    db.log("error", f"Send to {m['phone']} failed: {err}")
    db.notify("alert", f"WhatsApp send failed: {err}", f"/chats/{m['phone']}")
    return False, err


async def send_manual(phone: str, text: str) -> tuple[bool, str]:
    mid = db.add_message(phone, "out", text, "pending", "saurabh")
    return await send(mid, manual=True)
