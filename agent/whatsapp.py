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
    number_id: str = ""
    media: dict | None = None   # {"id", "mime", "filename", "voice"} for photos, files, voice notes, videos, stickers


MEDIA_KINDS = ("image", "video", "document", "audio", "sticker")
LABELS = {"image": "photo", "video": "video", "document": "file", "audio": "audio", "sticker": "sticker"}


def describe(m: dict) -> tuple[str, dict | None]:
    """The text we keep for one incoming WhatsApp message, plus its media details if it carries a file."""
    kind = m.get("type", "unknown")
    if kind == "text":
        return m.get("text", {}).get("body", ""), None
    if kind == "button":
        return m.get("button", {}).get("text", ""), None
    if kind == "interactive":
        it = m.get("interactive", {})
        return (it.get("button_reply") or it.get("list_reply") or {}).get("title", ""), None
    if kind in MEDIA_KINDS:
        obj = m.get(kind, {}) or {}
        voice = kind == "audio" and bool(obj.get("voice"))
        label = "voice note" if voice else LABELS[kind]
        if kind == "document" and obj.get("filename"):
            label += f": {obj['filename']}"
        caption = (obj.get("caption") or "").strip()
        text = f"[{label}]" + (f" {caption}" if caption else "")
        media = {"id": obj.get("id", ""), "mime": (obj.get("mime_type") or "").split(";")[0].strip(),
                 "filename": obj.get("filename", ""), "voice": voice, "kind": kind}
        return text, media if media["id"] else None
    if kind == "location":
        loc = m.get("location", {})
        where = " ".join(x for x in (loc.get("name", ""), loc.get("address", "")) if x)
        lat, lng = loc.get("latitude"), loc.get("longitude")
        link = f" https://maps.google.com/?q={lat},{lng}" if lat is not None and lng is not None else ""
        return f"[location] {where}{link}".replace("  ", " ").strip(), None
    if kind == "contacts":
        parts = []
        for c in m.get("contacts", []) or []:
            name = (c.get("name") or {}).get("formatted_name", "")
            phones = ", ".join(p.get("phone", "") for p in c.get("phones", []) or [] if p.get("phone"))
            parts.append(" ".join(x for x in (name, phones) if x))
        return "[contact card] " + "; ".join(p for p in parts if p), None
    if kind == "reaction":
        return f"[reaction] {(m.get('reaction') or {}).get('emoji', '')}".strip(), None
    if kind == "order":
        items = (m.get("order") or {}).get("product_items", []) or []
        lines = [f"{i.get('quantity', '?')} x {i.get('product_retailer_id', '?')} @ {i.get('item_price', '?')} "
                 f"{i.get('currency', '')}".strip() for i in items]
        return "[order from catalog] " + "; ".join(lines), None
    if kind == "unsupported":
        err = (m.get("errors") or [{}])[0]
        why = (err.get("error_data") or {}).get("details") or err.get("title") or "type not supported"
        return (f"[unsupported message: WhatsApp did not pass it on ({why}). Often a view-once photo, a poll, "
                "an event or a new kind of message]"), None
    return f"[{kind}]", None


def valid_signature(body: bytes, header: str | None) -> bool:
    secret = config.get("META_APP_SECRET")
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def summarize(payload: dict) -> dict:
    """What a webhook call carried, for the Activity box: counts and the phone number ids it was for."""
    msgs = statuses = 0
    number_ids: list[str] = []
    fields: list[str] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {}) or {}
            fields.append(change.get("field", ""))
            nid = (value.get("metadata") or {}).get("phone_number_id", "")
            if nid and nid not in number_ids:
                number_ids.append(nid)
            msgs += len(value.get("messages", []) or [])
            statuses += len(value.get("statuses", []) or [])
    return {"messages": msgs, "statuses": statuses, "number_ids": number_ids, "fields": sorted(set(fields))}


def parse(payload: dict) -> list[Inbound]:
    """Pull customer messages out of a webhook payload. Status updates are ignored.

    Messages for any phone number id are kept: with Meta's newer account model the same business number can
    reach us under more than one id (one per messaging account), and dropping them silently is how messages
    got lost. Replies always go out through our own WA_PHONE_NUMBER_ID; duplicates are dropped by message id.
    """
    out: list[Inbound] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            meta = value.get("metadata", {})
            names = {c.get("wa_id"): c.get("profile", {}).get("name", "") for c in value.get("contacts", [])}
            for m in value.get("messages", []):
                kind = m.get("type", "unknown")
                text, media = describe(m)
                if m.get("referral"):  # came from a click-to-WhatsApp ad or post
                    ref = m["referral"]
                    text += f"\n[came from ad/post: {ref.get('headline') or ref.get('source_url') or ref.get('source_type', '')}]"
                sender = m.get("from", "")
                out.append(Inbound(m.get("id", ""), sender, names.get(sender, ""), kind, text,
                                   meta.get("phone_number_id", ""), media))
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
                # blue ticks + "typing..." for the customer while the agent writes the reply
                json={"messaging_product": "whatsapp", "status": "read", "message_id": wa_id,
                      "typing_indicator": {"type": "text"}},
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


# ---------- webhook ownership ----------
# Meta forwards incoming WhatsApp messages to our app only if (1) the app's webhook URL points here with the
# "messages" field on, and (2) the app is subscribed to the WhatsApp business account. An old test bot can
# also set an "override" URL per account that wins over (1). check_and_fix() looks at all of it.

async def _graph(method: str, path: str, token: str | None = None, **kw) -> dict:
    token = token or config.get("WA_ACCESS_TOKEN")
    if not token:
        raise RuntimeError("WhatsApp token not set (Keys page)")
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.request(method, f"https://graph.facebook.com/{GRAPH_VERSION}/{path.lstrip('/')}",
                                 headers={"Authorization": f"Bearer {token}"}, **kw)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code >= 400:
        err = data.get("error", {}) if isinstance(data, dict) else {}
        raise RuntimeError(f"Meta {err.get('code', r.status_code)}: {err.get('message', r.text[:200])}")
    return data


async def check_and_fix(our_url: str, fix: bool = True) -> dict:
    """Returns {"ok": bool, "lines": [plain-English findings], "fixed": [what was changed]}."""
    lines: list[str] = []
    fixed: list[str] = []
    problems = 0
    token = config.get("WA_ACCESS_TOKEN")
    info = (await _graph("GET", "debug_token", params={"input_token": token})).get("data") or {}
    app_id = str(info.get("app_id") or "")
    if not info.get("is_valid", True):
        return {"ok": False, "lines": ["The WhatsApp token is not valid any more. Make a new one and paste it on Keys."],
                "fixed": []}
    wabas: list[str] = []
    for sc in info.get("granular_scopes", []):
        if sc.get("scope") in ("whatsapp_business_management", "whatsapp_business_messaging"):
            wabas += [str(x) for x in sc.get("target_ids") or [] if str(x) not in wabas]
    for extra in config.get("META_WABA_ID").replace(" ", "").split(","):
        if extra and extra not in wabas:
            wabas.append(extra)
    if not wabas:
        # A system-user token with full access lists no target ids, so ask Meta which accounts it was given.
        who = str(info.get("user_id") or "me")
        try:
            got = (await _graph("GET", f"{who}/assigned_whatsapp_business_accounts",
                                params={"fields": "id,name", "limit": 50})).get("data", [])
            wabas = [str(a.get("id")) for a in got if a.get("id")]
            if got:
                lines.append("WhatsApp accounts given to this token: "
                             + ", ".join(f"{a.get('name', '?')} ({a.get('id')})" for a in got) + ".")
        except Exception as e:
            lines.append(f"Could not list the WhatsApp accounts given to this token ({e}).")
    lines.append(f"Token belongs to app {app_id or '?'}; it can manage {len(wabas)} WhatsApp account(s).")
    if not wabas:
        problems += 1
        lines.append("No WhatsApp account found for this token, so the server cannot check or fix which app gets "
                     "messages. In Meta Business settings give the system user the 'Arambhika Agent' account.")

    # 1) app-level webhook URL and fields
    secret = config.get("META_APP_SECRET")
    if app_id and secret:
        app_token = f"{app_id}|{secret}"
        try:
            subs = await _graph("GET", f"{app_id}/subscriptions", token=app_token)
            sub = next((x for x in subs.get("data", []) if x.get("object") == "whatsapp_business_account"), None)
            current = (sub or {}).get("callback_url", "")
            fields = [f.get("name", "") for f in (sub or {}).get("fields", []) if f.get("name")]
            good_url = current.rstrip("/") == our_url.rstrip("/")
            lines.append(f"App webhook URL: {current or 'not set'}{' (this server)' if good_url else ''}; "
                         f"fields: {', '.join(fields) or 'none'}.")
            if not good_url or "messages" not in fields:
                problems += 1
                if fix:
                    want = sorted(set(fields) | {"messages"})
                    await _graph("POST", f"{app_id}/subscriptions", token=app_token, data={
                        "object": "whatsapp_business_account", "callback_url": our_url,
                        "verify_token": config.get("WA_VERIFY_TOKEN"), "fields": ",".join(want)})
                    fixed.append("set the app webhook to this server with the 'messages' field")
        except Exception as e:
            problems += 1
            lines.append(f"Could not read the app webhook settings: {e}")
    else:
        lines.append("App secret or app id missing, so the app webhook URL was not checked.")

    # 2) is our sending number inside one of those accounts?
    our_number = config.get("WA_PHONE_NUMBER_ID")
    number_home = ""
    for waba in wabas:
        try:
            nums = (await _graph("GET", f"{waba}/phone_numbers",
                                 params={"fields": "id,display_phone_number,verified_name"})).get("data", [])
        except Exception as e:
            lines.append(f"Account {waba}: could not list phone numbers ({e}).")
            continue
        shown = ", ".join(f"{n.get('display_phone_number', '?')} (id {n.get('id')})" for n in nums) or "none"
        lines.append(f"Account {waba}: numbers {shown}.")
        if any(str(n.get("id")) == str(our_number) for n in nums):
            number_home = waba
    if our_number and wabas and not number_home:
        problems += 1
        lines.append(f"Our phone number id {our_number} (Keys page) is not in any account this token manages, "
                     "so Meta may send its messages somewhere else.")

    # 3) subscription of our app to each WhatsApp account, and overrides
    for waba in wabas:
        try:
            data = await _graph("GET", f"{waba}/subscribed_apps")
        except Exception as e:
            problems += 1
            lines.append(f"Account {waba}: could not read subscriptions ({e}).")
            continue
        apps = data.get("data", [])
        names = [(a.get("whatsapp_business_api_data") or {}).get("name", "?") for a in apps]
        ours = next((a for a in apps if str((a.get("whatsapp_business_api_data") or {}).get("id", "")) == app_id), None)
        override = (ours or {}).get("override_callback_uri", "")
        lines.append(f"Account {waba}: apps getting messages: {', '.join(names) or 'none'}"
                     + (f"; our override URL: {override}" if override else ""))
        if ours is None or (override and override.rstrip("/") != our_url.rstrip("/")):
            problems += 1
            if fix:
                body = {"override_callback_uri": our_url, "verify_token": config.get("WA_VERIFY_TOKEN")} if override else {}
                await _graph("POST", f"{waba}/subscribed_apps", data=body)
                fixed.append(f"account {waba}: " + ("pointed our override back to this server" if override
                                                     else "subscribed our app so its messages come here"))
    ok = problems == 0 or (fix and len(fixed) == problems)
    return {"ok": ok, "lines": lines, "fixed": fixed}
