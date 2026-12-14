"""WhatsApp Cloud API: webhook parsing, signature check and sending."""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass

import httpx

from . import config

GRAPH_VERSION = "v26.0"


@dataclass
class Inbound:
    wa_id: str
    phone: str
    name: str
    kind: str
    text: str


def valid_signature(body: bytes, header: str | None) -> bool:
    secret = config.get("META_APP_SECRET")
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def parse(payload: dict) -> list[Inbound]:
    """Pull customer messages out of a webhook payload. Status updates are ignored."""
    own_number_id = config.get("WA_PHONE_NUMBER_ID")
    out: list[Inbound] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            meta = value.get("metadata", {})
            if own_number_id and meta.get("phone_number_id") and meta["phone_number_id"] != own_number_id:
                continue
            names = {c.get("wa_id"): c.get("profile", {}).get("name", "") for c in value.get("contacts", [])}
            for m in value.get("messages", []):
                kind = m.get("type", "unknown")
                if kind == "text":
                    text = m.get("text", {}).get("body", "")
                elif kind == "button":
                    text = m.get("button", {}).get("text", "")
                elif kind == "interactive":
                    it = m.get("interactive", {})
                    text = (it.get("button_reply") or it.get("list_reply") or {}).get("title", "")
                elif kind in ("image", "video", "document", "audio", "sticker"):
                    text = m.get(kind, {}).get("caption", "") or f"[{kind}]"
                elif kind == "location":
                    loc = m.get("location", {})
                    text = f"[location] {loc.get('name', '')} {loc.get('address', '')}".strip()
                else:
                    text = f"[{kind}]"
                sender = m.get("from", "")
                out.append(Inbound(m.get("id", ""), sender, names.get(sender, ""), kind, text))
    return out


async def send_text(phone: str, text: str) -> tuple[bool, str, str]:
    """Send a free-form text. Returns (ok, wa_message_id, error)."""
    token = config.get("WA_ACCESS_TOKEN")
    number_id = config.get("WA_PHONE_NUMBER_ID")
    if not token or not number_id:
        return False, "", "WhatsApp token or phone number ID not set (Keys page)"
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{number_id}/messages"
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": phone,
            "type": "text", "text": {"preview_url": True, "body": text[:4096]}}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
        data = r.json()
    except Exception as e:  # network or JSON error
        return False, "", f"send failed: {e}"
    if r.status_code >= 400:
        err = data.get("error", {})
        return False, "", f"{err.get('code', r.status_code)}: {err.get('message', r.text[:300])}"
    return True, (data.get("messages") or [{}])[0].get("id", ""), ""


async def mark_read(wa_id: str) -> None:
    token = config.get("WA_ACCESS_TOKEN")
    number_id = config.get("WA_PHONE_NUMBER_ID")
    if not token or not number_id or not wa_id:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                f"https://graph.facebook.com/{GRAPH_VERSION}/{number_id}/messages",
                json={"messaging_product": "whatsapp", "status": "read", "message_id": wa_id},
                headers={"Authorization": f"Bearer {token}"},
            )
    except Exception:
        pass


async def send_media(phone: str, path, mime: str, caption: str = "", filename: str = "") -> tuple[bool, str, str]:
    """Upload a file to WhatsApp and send it as image, video or document. Returns (ok, wa_message_id, error)."""
    token = config.get("WA_ACCESS_TOKEN")
    number_id = config.get("WA_PHONE_NUMBER_ID")
    if not token or not number_id:
        return False, "", "WhatsApp token or phone number ID not set (Keys page)"
    kind = "image" if mime in ("image/jpeg", "image/png") else "video" if mime in ("video/mp4", "video/3gpp") else "document"
    base = f"https://graph.facebook.com/{GRAPH_VERSION}/{number_id}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            with open(path, "rb") as f:
                up = await client.post(f"{base}/media", headers=headers,
                                       data={"messaging_product": "whatsapp", "type": mime},
                                       files={"file": (filename or "file", f, mime)})
            media = up.json()
            if up.status_code >= 400 or "id" not in media:
                err = media.get("error", {})
                return False, "", f"upload {err.get('code', up.status_code)}: {err.get('message', up.text[:200])}"
            obj: dict = {"id": media["id"]}
            if caption:
                obj["caption"] = caption[:1000]
            if kind == "document":
                obj["filename"] = filename or "file"
            r = await client.post(f"{base}/messages", headers=headers, json={
                "messaging_product": "whatsapp", "recipient_type": "individual", "to": phone, "type": kind, kind: obj})
            data = r.json()
    except Exception as e:
        return False, "", f"send failed: {e}"
    if r.status_code >= 400:
        err = data.get("error", {})
        return False, "", f"{err.get('code', r.status_code)}: {err.get('message', r.text[:300])}"
    return True, (data.get("messages") or [{}])[0].get("id", ""), ""


async def send_image_link(phone: str, url: str, caption: str = "") -> tuple[bool, str, str]:
    """Send a picture that is already online (e.g. the store's product image)."""
    token = config.get("WA_ACCESS_TOKEN")
    number_id = config.get("WA_PHONE_NUMBER_ID")
    if not token or not number_id:
        return False, "", "WhatsApp token or phone number ID not set (Keys page)"
    image: dict = {"link": url}
    if caption:
        image["caption"] = caption[:1000]
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(f"https://graph.facebook.com/{GRAPH_VERSION}/{number_id}/messages",
                                  headers={"Authorization": f"Bearer {token}"},
                                  json={"messaging_product": "whatsapp", "recipient_type": "individual", "to": phone,
                                        "type": "image", "image": image})
        data = r.json()
    except Exception as e:
        return False, "", f"send failed: {e}"
    if r.status_code >= 400:
        err = data.get("error", {})
        return False, "", f"{err.get('code', r.status_code)}: {err.get('message', r.text[:300])}"
    return True, (data.get("messages") or [{}])[0].get("id", ""), ""
