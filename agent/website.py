"""Products from the arambhika.com website: the same names, details, prices, links and photos customers see.

Every product page carries schema.org JSON (name, SKU, category, description, photos, price, stock, page link)
and the site lists all live product pages in /product-sitemap.xml. The website is the source of truth; Zoho, when
connected, only adds its product id (so notes and files saved on a product stay with it), stock number and HSN.
Products in the excluded categories (Cells, BMS; setting kb_exclude_categories) are left out.
"""
from __future__ import annotations

import asyncio
import html
import json
import re

import httpx

from . import config, db, zoho

SITE = "https://www.arambhika.com"
UA = {"User-Agent": "ArambhikaAgent/1.0 (product sync)"}


def excluded(category: str) -> bool:
    """Whole names only: "BMS", "Cells", and leaf categories under Cells ("LFP Cylindrical Cells"); not "Cell Holder"."""
    c = (category or "").strip().lower()
    return any(c == n or c.endswith(" " + n) for n in zoho.excluded_names())


def parse_sitemap(xml: str) -> list[str]:
    return [m.strip() for m in re.findall(r"<loc>https?://[^<]*/product/([^<]+)</loc>", xml or "")]


def parse_page(slug: str, page: str) -> dict | None:
    """One product page -> products-table fields. None if the page has no product data."""
    product, faq = None, []
    for block in re.findall(r'<script type="application/ld\+json">(.*?)</script>', page or "", re.S):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        for g in data.get("@graph", [data]) if isinstance(data, dict) else []:
            if g.get("@type") == "Product" and product is None:
                product = g
            elif g.get("@type") == "FAQPage":
                faq = [(q.get("name", ""), (q.get("acceptedAnswer") or {}).get("text", "")) for q in g.get("mainEntity") or []]
    if not product or not product.get("name"):
        return None
    offer = product.get("offers") or {}
    if isinstance(offer, list):
        offer = offer[0] if offer else {}
    desc = html.unescape(product.get("description") or "").strip()
    unit = re.search(r"\bper\s+([A-Za-z]+)\b", desc)
    moq = re.search(r"Minimum order\s+([\d.]+)", desc)
    images = product.get("image") or []
    images = [images] if isinstance(images, str) else images
    images = [u for u in images if u and "/assets/logo" not in u]
    price = _num(offer.get("price"))
    stock_word = (offer.get("availability") or "").rsplit("/", 1)[-1]
    faq_text = "\n".join(f"Q: {q}\nA: {a}" for q, a in faq if q and a)
    return {
        "name": html.unescape(product["name"]).strip(), "category": product.get("category") or "",
        "url": slug, "min_rate": price, "max_rate": price,
        "stock": None if not stock_word else (1.0 if stock_word in ("InStock", "LimitedAvailability") else 0.0),
        "status": "active", "description": (desc + ("\n" + faq_text if faq_text else ""))[:4000],
        "images": json.dumps(images), "image_doc_id": "", "image_name": "",
        "unit": unit.group(1).lower() if unit else "", "sku": product.get("sku") or "",
        "brand": ((product.get("brand") or {}).get("name") if isinstance(product.get("brand"), dict) else product.get("brand")) or "",
        "moq": _num(moq.group(1)) if moq else None, "visible": 1, "category_path": product.get("category") or "",
        "stock_word": stock_word,
    }


async def _zoho_index() -> dict[str, dict]:
    """Zoho products by their website address (name rule), or {} if Zoho is not connected / fails."""
    if not config.is_set("ZOHO_REFRESH_TOKEN"):
        return {}
    try:
        rows = await zoho.fetch_products()
    except Exception as e:
        db.log("products", f"Zoho not used for extra fields this time: {e}")
        return {}
    return {zoho.site_slug(p.get("name", "")): p for p in rows}


async def sync_products() -> int:
    async with httpx.AsyncClient(timeout=30, headers=UA, follow_redirects=True) as client:
        r = await client.get(f"{SITE}/product-sitemap.xml")
        if r.status_code != 200:
            raise RuntimeError(f"arambhika.com product list did not open (HTTP {r.status_code})")
        slugs = list(dict.fromkeys(parse_sitemap(r.text)))
        if not slugs:
            raise RuntimeError("arambhika.com product list is empty")
        sem = asyncio.Semaphore(6)

        async def fetch(slug: str) -> tuple[str, dict | None]:
            async with sem:
                for _ in range(2):
                    try:
                        resp = await client.get(f"{SITE}/product/{slug}")
                        if resp.status_code == 200:
                            return slug, parse_page(slug, resp.text)
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(1)
                return slug, None

        pages = await asyncio.gather(*(fetch(s) for s in slugs))
    zmap = await _zoho_index()
    with db.connect() as c:
        old_ids = {r["url"]: r["id"] for r in c.execute("SELECT id, url FROM products WHERE url!=''")}
    kept, left_out, failed = [], {}, []
    with db.connect() as c:
        for slug, row in pages:
            if row is None:
                failed.append(slug)
                continue
            if excluded(row["category"]):
                left_out[row["category"]] = left_out.get(row["category"], 0) + 1
                continue
            z = zmap.get(slug)
            row.pop("stock_word")
            if z:
                v0 = (z.get("variants") or [{}])[0]
                row["id"] = str(z.get("product_id"))
                row["hsn"] = v0.get("hsn_or_sac") or ""
                row["stock"] = zoho._num(z.get("overall_stock")) if z.get("overall_stock") is not None else row["stock"]
                row["zoho_modified"] = str(z.get("last_modified_time") or "")
            else:
                row["id"] = old_ids.get(slug) or f"web-{slug}"
            row["updated_at"] = db.iso()
            cols = list(row)
            c.execute(f"INSERT INTO products({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
                      "ON CONFLICT(id) DO UPDATE SET " + ", ".join(f"{k}=excluded.{k}" for k in cols if k != "id"),
                      tuple(row.values()))
            kept.append(row["id"])
    gone = 0
    if kept and len(failed) < len(slugs) / 4:  # never wipe the list because the site had a bad moment
        with db.connect() as c:
            marks = ",".join("?" * len(kept))
            gone = c.execute(f"DELETE FROM products WHERE id NOT IN ({marks})", tuple(kept)).rowcount
    db.set_setting("kb_excluded_last", ", ".join(f"{k} ({n})" for k, n in sorted(left_out.items())))
    db.set_setting("kb_last_sync", db.iso())
    db.log("products", f"Refreshed {len(kept)} products from arambhika.com; left out {sum(left_out.values())} "
                       f"({', '.join(sorted(left_out)) or 'none'}); {len(failed)} pages did not open; removed {gone} old")
    return len(kept)


def _num(v):
    try:
        return None if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return None
