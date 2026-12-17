"""Zoho Commerce product sync (read-only)."""
from __future__ import annotations

import re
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


DEFAULT_EXCLUDED = "BMS, Cells"   # Saurabh (17 Dec): the agent must not offer cells or BMS


def excluded_names() -> set[str]:
    raw = db.get_setting("kb_exclude_categories") or DEFAULT_EXCLUDED
    return {x.strip().lower() for x in raw.split(",") if x.strip()}


SITE = "https://www.arambhika.com"


def site_slug(name: str) -> str:
    """arambhika.com builds each product page address from the product name (checked on all 265 live pages)."""
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


async def fetch_products() -> list[dict]:
    """All Zoho Commerce products (raw). The website sync uses them only for ids, stock and HSN."""
    token = await access_token()
    org = db.get_setting("zoho_org_id")
    headers = {"Authorization": f"Zoho-oauthtoken {token}", "X-com-zoho-store-organizationid": str(org)}
    base = f"https://commerce.zoho.{db.get_setting('zoho_domain')}/store/api/v1/products"
    out: list[dict] = []
    async with httpx.AsyncClient(timeout=60) as client:
        for page in range(1, 50):
            r = await client.get(base, params={"page": page, "per_page": 200}, headers=headers)
            data = r.json()
            if r.status_code >= 400 or data.get("code", 0) != 0:
                raise RuntimeError(f"Zoho Commerce error: {data.get('message', r.text[:200])}")
            out += data.get("products", [])
            if not data.get("page_context", {}).get("has_more_page"):
                break
    return out


async def sync_products() -> int:
    """Kept for old callers: products now come from the website (website.sync_products)."""
    from . import website
    return await website.sync_products()


def _num(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None

