"""Safety checks applied before any WhatsApp message leaves the server."""
from __future__ import annotations

import re

from . import db

STOP_WORDS = {"stop", "unsubscribe", "band karo", "बंद", "stop messages"}


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10:  # Indian mobile without country code
        digits = "91" + digits
    return digits


def is_stop(text: str) -> bool:
    return text.strip().lower() in STOP_WORDS


def can_send(phone: str, *, manual: bool = False, continuation: bool = False) -> tuple[bool, str]:
    """Return (allowed, reason). manual=True means Saurabh pressed send himself."""
    s = db.all_settings()
    contact = db.get_contact(phone)
    if contact is None:
        return False, "unknown contact"
    if contact["opted_out"]:
        return False, "customer sent STOP"
    if s["audience"] != "everyone" and phone not in {normalize_phone(p) for p in s["allowlist"]}:
        return False, "number not in test list (Settings > Who can get replies)"
    if not db.within_service_window(phone):
        return False, "more than 24 h since the customer's last message (WhatsApp rule)"
    if db.sent_today() >= int(s["max_sends_per_day"]):
        return False, "daily send limit reached"
    if not manual:
        if s["kill_switch"]:
            return False, "kill switch is on"
        if contact["takeover"]:
            return False, "you took over this chat"
        is_test = phone in {normalize_phone(p) for p in s["allowlist"]}
        if not is_test and not continuation and db.replies_today(phone) >= int(s["max_replies_per_number_per_day"]):
            return False, "daily limit for this number reached"
    return True, "ok"
