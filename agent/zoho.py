"""Zoho Commerce product sync (read-only)."""
from __future__ import annotations

import time

import httpx

from . import config, db

_token: dict[str, float | str] = {"value": "", "expires": 0.0}


def _accounts_url() -> str:
    return f"https://accounts.zoho.{db.get_setting('zoho_domain')}/oauth/v2/token"


async def exchange_grant_code(code: str) -> tuple[bool, str]:
    """Turn a Self Client grant code into a refresh token and store it."""
    cid, secret = config.get("ZOHO_CLIENT_ID"), config.get("ZOHO_CLIENT_SECRET")
    if not cid or not secret:
        return False, "Set Zoho client ID and secret first"
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(_accounts_url(), data={
            "grant_type": "authorization_code", "client_id": cid, "client_secret": secret, "code": code.strip()})
    data = r.json()
    if "refresh_token" not in data:
        return False, f"Zoho said: {data.get('error', r.text[:200])}"
    config.set_values({"ZOHO_REFRESH_TOKEN": data["refresh_token"]})
    _token.update(value=data.get("access_token", ""), expires=time.time() + int(data.get("expires_in", 3600)) - 120)
    return True, "Zoho connected"


async def access_token() -> str:
    if _token["value"] and time.time() < float(_token["expires"]):
        return str(_token["value"])
    refresh = config.get("ZOHO_REFRESH_TOKEN")
    if not refresh:
        raise RuntimeError("Zoho is not connected (Keys page)")
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(_accounts_url(), data={
            "grant_type": "refresh_token", "refresh_token": refresh,
            "client_id": config.get("ZOHO_CLIENT_ID"), "client_secret": config.get("ZOHO_CLIENT_SECRET")})
    data = r.json()
    if "access_token" not in data:
        raise RuntimeError(f"Zoho token refresh failed: {data.get('error', r.text[:200])}")
    _token.update(value=data["access_token"], expires=time.time() + int(data.get("expires_in", 3600)) - 120)
    return data["access_token"]


async def sync_products() -> int:
    token = await access_token()
    org = db.get_setting("zoho_org_id")
    base = f"https://commerce.zoho.{db.get_setting('zoho_domain')}/store/api/v1/products"
    headers = {"Authorization": f"Zoho-oauthtoken {token}", "X-com-zoho-store-organizationid": str(org)}
    page, total = 1, 0
    seen: set[str] = set()
    async with httpx.AsyncClient(timeout=60) as client:
        while page < 50:
            r = await client.get(base, params={"page": page, "per_page": 200}, headers=headers)
            data = r.json()
            if r.status_code >= 400 or data.get("code", 0) != 0:
                raise RuntimeError(f"Zoho Commerce error: {data.get('message', r.text[:200])}")
            rows = data.get("products", [])
            with db.connect() as c:
                for p in rows:
                    pid = str(p.get("product_id"))
                    seen.add(pid)
                    desc = p.get("product_short_description") or p.get("product_description") or p.get("description") or ""
                    c.execute(
                        "INSERT INTO products(id,name,category,url,min_rate,max_rate,stock,status,description,updated_at,"
                        "image_doc_id,image_name,unit) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                        "name=excluded.name, unit=excluded.unit, image_doc_id=excluded.image_doc_id, image_name=excluded.image_name, "
                        "category=excluded.category, url=excluded.url, min_rate=excluded.min_rate, "
                        "max_rate=excluded.max_rate, stock=excluded.stock, status=excluded.status, "
                        "description=excluded.description, updated_at=excluded.updated_at",
                        (pid, p.get("name", ""), p.get("category_name", ""), p.get("url", ""),
                         _num(p.get("min_rate")), _num(p.get("max_rate")), _num(p.get("overall_stock")), p.get("status", ""),
                         _strip_html(desc)[:800], db.iso(), *_image(p), (p.get("unit") or "").lower()),
                    )
            total += len(rows)
            if not data.get("page_context", {}).get("has_more_page"):
                break
            page += 1
    if seen:
        with db.connect() as c:
            marks = ",".join("?" * len(seen))
            c.execute(f"DELETE FROM products WHERE id NOT IN ({marks})", tuple(seen))
    db.log("products", f"Synced {total} products from Zoho Commerce")
    return total


def _image(p: dict) -> tuple[str, str]:
    """Main picture of a product: (document id, file name) as Zoho Commerce stores it."""
    doc, name = str(p.get("document_id") or ""), p.get("document_name") or ""
    if not doc:
        docs = sorted(p.get("documents") or [], key=lambda d: d.get("attachment_order") or 99)
        if docs:
            doc, name = str(docs[0].get("document_id") or ""), docs[0].get("file_name") or ""
    return doc, name


def _num(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _strip_html(s: str) -> str:
    import re
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()
