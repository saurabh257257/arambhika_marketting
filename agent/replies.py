"""What happens when a WhatsApp message arrives, and when a reply is approved."""
from __future__ import annotations

import asyncio
import logging

from . import brain, db, guard, whatsapp

log = logging.getLogger("agent.replies")
DEBOUNCE_SECONDS = 6.0
SAFE_PRICE_REPLY = ("Thanks for asking! Our team will confirm the exact price for you shortly. "
                    "Could you share the quantity you need?")


async def handle_inbound(msg: whatsapp.Inbound) -> None:
    phone = guard.normalize_phone(msg.phone)
    db.upsert_contact(phone, msg.name)
    mid = db.add_message(phone, "in", msg.text, "received", "customer", wa_id=msg.wa_id, kind=msg.kind)
    if mid is None:
        return  # duplicate delivery
    db.log("whatsapp", f"From {phone}: {msg.text[:200]}")
    await whatsapp.mark_read(msg.wa_id)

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
        db.notify("info", f"New message from {contact['name'] or phone} (you are handling this chat)", f"/chats/{phone}")
        return

    await asyncio.sleep(DEBOUNCE_SECONDS)
    if db.latest_inbound_id(phone) != mid:
        return  # a newer message arrived; that one will answer everything
    await respond(phone)


async def respond(phone: str) -> None:
    s = db.all_settings()
    contact = db.get_contact(phone)
    try:
        result = await brain.draft_reply(phone)
    except Exception as e:
        log.exception("draft failed")
        db.log("error", f"Reply for {phone} failed: {e}")
        db.notify("alert", f"Could not draft a reply for {contact['name'] or phone}: {e}", f"/chats/{phone}")
        return

    fields = {"lead_score": result["lead_score"], "lead_reason": result["lead_reason"], "summary": result["summary"]}
    if result.get("customer_name") and not contact["name"]:
        fields["name"] = result["customer_name"]
    db.update_contact(phone, **fields)
    who = fields.get("name") or contact["name"] or phone
    if result["lead_score"] >= int(s["hot_lead_score"]) and contact["lead_score"] < int(s["hot_lead_score"]):
        db.notify("lead", f"Hot lead ({result['lead_score']}): {who}. {result['summary']}", f"/chats/{phone}")
    if result["needs_human"]:
        db.notify("alert", f"{who} needs you: {result['summary']}", f"/chats/{phone}")

    reply = (result.get("reply") or "").strip()
    if not reply:
        db.log("whatsapp", f"No reply needed for {phone} ({result['intent']})")
        return

    meta = {k: result[k] for k in ("intent", "lead_score", "needs_human", "usage")}
    bad_prices = brain.unverified_prices(reply)
    if bad_prices:
        # Never quote a price that is not in Zoho or the knowledge base: send a safe reply, keep the draft for review.
        db.add_message(phone, "out", reply, "rejected", "agent",
                       meta={**meta, "hold_reason": f"price not in Zoho: {', '.join(bad_prices)}"})
        db.notify("alert", f"{who} asked about price; draft quoted unverified {', '.join(bad_prices)}. Sent a safe reply instead.",
                  f"/chats/{phone}")
        reply = SAFE_PRICE_REPLY
    allowed, reason = guard.can_send(phone)
    mid = db.add_message(phone, "out", reply, "pending", "agent", meta={**meta, "hold_reason": reason})
    if allowed:
        await send(mid)
    else:
        db.log("guard", f"Reply to {phone} not sent: {reason}")
        db.notify("approval", f"Reply to {who} not sent ({reason}). Send it by hand if you want.", f"/chats/{phone}#m{mid}")


async def send(mid: int, *, manual: bool = False, edited_text: str | None = None) -> tuple[bool, str]:
    m = db.get_message(mid)
    if m is None or m["direction"] != "out" or m["status"] not in ("pending", "failed", "blocked"):
        return False, "message is not waiting to be sent"
    text = (edited_text or m["body"]).strip()
    allowed, reason = guard.can_send(m["phone"], manual=manual)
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
