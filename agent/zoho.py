"""Zoho Commerce product sync (read-only)."""
from __future__ import annotations

import html
import json
import re
import time
from urllib.parse import quote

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


def category_tree(categories: list[dict]) -> tuple[dict[str, str], set[str]]:
    """(category id -> "Parent > Child" path, ids of excluded categories and everything under them)."""
    by_id = {str(c.get("category_id")): c for c in categories}
    names = excluded_names()

    def chain(cid: str) -> list[dict]:
        out, seen = [], set()
        while cid in by_id and cid not in seen and cid != "-1":
            seen.add(cid)
            out.append(by_id[cid])
            cid = str(by_id[cid].get("parent_category_id") or "")
        return out[::-1]

    paths, excluded = {}, set()
    for cid in by_id:
        ch = chain(cid)
        paths[cid] = " > ".join(c.get("name", "") for c in ch)
        # Match whole category names only, so "Cell Holder" is NOT caught by "Cells".
        if any((c.get("name") or "").strip().lower() in names for c in ch):
            excluded.add(cid)
    return paths, excluded


async def _get(client: httpx.AsyncClient, path: str, headers: dict, params: dict) -> dict:
    base = f"https://commerce.zoho.{db.get_setting('zoho_domain')}/store/api/v1/{path}"
    r = await client.get(base, params=params, headers=headers)
    data = r.json()
    if r.status_code >= 400 or data.get("code", 0) != 0:
        raise RuntimeError(f"Zoho Commerce error: {data.get('message', r.text[:200])}")
    return data


SITE = "https://www.arambhika.com"


def site_slug(name: str) -> str:
    """arambhika.com builds each product page address from the product name (checked on all 265 live pages)."""
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


async def site_pages(client: httpx.AsyncClient) -> dict[str, list[str]] | None:
    """Live product pages of arambhika.com and their pictures, from its product sitemap. None if unreachable."""
    try:
        r = await client.get(f"{SITE}/product-sitemap.xml", timeout=30)
        if r.status_code != 200:
            return None
        pages: dict[str, list[str]] = {}
        for block in re.findall(r"<url>(.*?)</url>", r.text, re.S):
            m = re.search(r"<loc>https?://[^<]*/product/([^<]+)</loc>", block)
            if m:
                pages[m.group(1).strip()] = [html.unescape(x) for x in re.findall(r"<image:loc>([^<]+)</image:loc>", block)]
        return pages or None
    except httpx.HTTPError:
        return None


async def sync_products() -> int:
    token = await access_token()
    org = db.get_setting("zoho_org_id")
    headers = {"Authorization": f"Zoho-oauthtoken {token}", "X-com-zoho-store-organizationid": str(org)}
    page, total, skipped = 1, 0, 0
    seen: set[str] = set()
    skipped_cats: dict[str, int] = {}
    no_page: list[str] = []
    async with httpx.AsyncClient(timeout=60) as client:
        cats = (await _get(client, "categories", headers, {"per_page": 5000})).get("categories", [])
        paths, excluded = category_tree(cats)
        site = await site_pages(client)
        while page < 50:
            data = await _get(client, "products", headers, {"page": page, "per_page": 200})
            rows = data.get("products", [])
            with db.connect() as c:
                for p in rows:
                    cid = str(p.get("category_id") or "")
                    if cid in excluded:
                        skipped += 1
                        skipped_cats[paths.get(cid) or p.get("category_name", "")] = \
                            skipped_cats.get(paths.get(cid) or p.get("category_name", ""), 0) + 1
                        continue
                    pid = str(p.get("product_id"))
                    seen.add(pid)
                    v = product_row(p, paths.get(cid, ""), site)
                    if site is not None and not v["visible"]:
                        no_page.append(v["name"])
                    cols = list(v)
                    c.execute(
                        f"INSERT INTO products({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
                        f"ON CONFLICT(id) DO UPDATE SET " + ", ".join(f"{k}=excluded.{k}" for k in cols if k != "id"),
                        tuple(v.values()))
            total += len(rows)
            if not data.get("page_context", {}).get("has_more_page"):
                break
            page += 1
    if total:
        # Removes products deleted in Zoho and products in excluded categories (cells, BMS).
        with db.connect() as c:
            marks = ",".join("?" * len(seen)) or "''"
            gone = c.execute(f"DELETE FROM products WHERE id NOT IN ({marks})", tuple(seen)).rowcount
    else:
        gone = 0
    db.set_setting("kb_no_site_page", ", ".join(sorted(no_page))[:3000] if site is not None else "")
    db.set_setting("kb_excluded_last", ", ".join(f"{k} ({n})" for k, n in sorted(skipped_cats.items())))
    db.log("products", f"Synced {len(seen)} products from Zoho Commerce; left out {skipped} in "
                       f"{', '.join(sorted(skipped_cats)) or 'no'} categories; removed {gone} old rows; "
                       + (f"{len(no_page)} have no page on arambhika.com" if site is not None else
                          "arambhika.com product list not reachable, links built from names"))
    return len(seen)


def product_row(p: dict, category_path: str = "", site: dict[str, list[str]] | None = None) -> dict:
    """Everything the agent may need about one Zoho Commerce product, as a products-table row."""
    variants = p.get("variants") or []
    v0 = variants[0] if variants else {}
    short = _strip_html(p.get("product_short_description") or "")
    long = _strip_html(p.get("product_description") or "")
    extra = _strip_html(p.get("description") or "")
    parts = [x for x in (short, long, extra) if x]
    desc = "\n".join(_dedupe([short, long, extra]))
    images = image_list(p)
    zoho_urls = [f"{SITE}/zimg/{d}/{quote(n)}" for d, n in images]
    slug = site_slug(p.get("name", ""))
    if site is None:          # site not reachable: trust the name rule, keep Zoho pictures
        on_site, urls = bool(slug) and p.get("show_in_storefront", True), zoho_urls
    else:
        if slug not in site and p.get("url") in site:
            slug = p["url"]
        on_site = slug in site
        # Same pictures the customer sees on the product page; Zoho's own if the page has none.
        urls = [u for u in site.get(slug, []) if "/assets/logo" not in u] or zoho_urls
    moq = v0.get("minimum_order_quantity")
    lines = []
    for v in variants if len(variants) > 1 else []:
        bits = [v.get("name") or ""]
        if v.get("sku"):
            bits.append(f"SKU {v['sku']}")
        if _num(v.get("rate")):
            bits.append(f"Rs {_num(v.get('rate')):g}")
        lines.append(" | ".join(b for b in bits if b))
    brackets = []
    for b in v0.get("price_brackets") or []:
        lo, rate = b.get("start_quantity") or b.get("min_quantity"), b.get("pricebook_rate") or b.get("rate")
        if lo and rate:
            brackets.append(f"from {lo}: Rs {rate}")
    return {
        "id": str(p.get("product_id")), "name": p.get("name", ""), "category": p.get("category_name", ""),
        "category_path": category_path, "url": slug if on_site else "",
        "min_rate": _num(p.get("min_rate")), "max_rate": _num(p.get("max_rate")),
        "stock": _num(p.get("overall_stock")), "status": p.get("status", ""),
        "description": desc[:4000], "updated_at": db.iso(),
        "image_doc_id": images[0][0] if images else "", "image_name": images[0][1] if images else "",
        "images": json.dumps(urls),
        "unit": (p.get("unit") or "").lower(), "brand": p.get("brand") or "",
        "sku": v0.get("sku") or "", "hsn": v0.get("hsn_or_sac") or "",
        "moq": _num(moq), "visible": 1 if on_site else 0,
        "variants": "\n".join(lines)[:2000], "price_brackets": "; ".join(brackets)[:500],
        "zoho_modified": str(p.get("last_modified_time") or ""),
    }


def image_list(p: dict) -> list[tuple[str, str]]:
    """All pictures of a product, the store's main one first: [(document id, file name)]."""
    out: list[tuple[str, str]] = []
    main = str(p.get("document_id") or "")
    docs = sorted(p.get("documents") or [], key=lambda d: d.get("attachment_order") or 99)
    if main:
        name = p.get("document_name") or next((d.get("file_name") for d in docs if str(d.get("document_id")) == main), "")
        if name:
            out.append((main, name))
    # Some products keep their pictures only on the variant (e.g. Kapton Tape - 25mmX30mtr).
    for v in p.get("variants") or []:
        docs += sorted(v.get("documents") or [], key=lambda d: d.get("attachment_order") or 99)
    for d in docs:
        doc = str(d.get("document_id") or "")
        if doc and d.get("file_name") and doc not in {x[0] for x in out}:
            out.append((doc, d["file_name"]))
    return out


def _image(p: dict) -> tuple[str, str]:
    imgs = image_list(p)
    return imgs[0] if imgs else ("", "")


def _dedupe(parts: list[str]) -> list[str]:
    """Drop empty texts and texts already contained in another one (Zoho often repeats the short text)."""
    def norm(x: str) -> str:
        return " ".join(x.lower().split())
    clean = [x for x in parts if x]
    out: list[str] = []
    for x in clean:
        n = norm(x)
        if any(n in norm(y) and len(norm(y)) > len(n) for y in clean) or n in {norm(y) for y in out}:
            continue
        out.append(x)
    return out


def _num(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None


def _strip_html(s: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or ""))).strip()
