"""Product sync from Zoho Commerce: excluded categories, full details, pictures and links."""
import asyncio

import httpx

from agent import core, db, library, replies, tools, zoho

CATS = [
    {"category_id": "-1", "name": "ROOT", "parent_category_id": "-1"},
    {"category_id": "10", "name": "Cells", "parent_category_id": "-1"},
    {"category_id": "11", "name": "LFP Cylindrical Cells", "parent_category_id": "10"},
    {"category_id": "12", "name": "Prismatic Cells", "parent_category_id": "10"},
    {"category_id": "20", "name": "BMS", "parent_category_id": "-1"},
    {"category_id": "30", "name": "Cell Holder", "parent_category_id": "-1"},
    {"category_id": "31", "name": "Cell Holder General Use", "parent_category_id": "30"},
    {"category_id": "40", "name": "Nickels Strips", "parent_category_id": "-1"},
    {"category_id": "41", "name": "Nickel Strip Plated", "parent_category_id": "40"},
]

PLATED = {
    "product_id": "4027527000000070849", "name": "Nickel Strip Plated 1P 8x0.30 mm", "brand": "Arambhika",
    "unit": "KG", "category_id": "41", "category_name": "Nickel Strip Plated",
    "description": "Nickel-plated strip for welding lithium-ion battery packs. Sold per KG.",
    "product_description": "Nickel Strip Plated 1P 8x0.30 mm  Type: Single strip (1P) Width: 8 mm\nThickness: 0.30 mm",
    "product_short_description": "Nickel plated single strip, 8 mm wide, 0.30 mm thick.",
    "url": "nickel-strip-plated-1p-8x0-30-mm", "show_in_storefront": True, "status": "active",
    "document_id": "4027527000000116648", "document_name": "NPT4 Nickel Strip Plated 1P 8x0.30 mm Image.jpeg",
    "documents": [
        {"document_id": "4027527000000131119", "file_name": "NPT4  Nickel Strip Plated 1P 8x0.30 mm.jpg", "attachment_order": 2},
        {"document_id": "4027527000000116648", "file_name": "NPT4 Nickel Strip Plated 1P 8x0.30 mm Image.jpeg", "attachment_order": 1},
    ],
    "min_rate": 490, "max_rate": 490, "overall_stock": 0, "last_modified_time": "1797053592666",
    "variants": [{"sku": "PNPT4", "hsn_or_sac": "85079090", "minimum_order_quantity": 3, "rate": 490, "price_brackets": []}],
}


def _p(pid, name, cid, url):
    return {"product_id": pid, "name": name, "category_id": cid, "category_name": name, "url": url,
            "status": "active", "variants": [{}]}


def test_category_tree_excludes_cells_and_bms_but_not_cell_holder():
    paths, excluded = zoho.category_tree(CATS)
    assert excluded == {"10", "11", "12", "20"}
    assert paths["41"] == "Nickels Strips > Nickel Strip Plated"
    db.set_setting("kb_exclude_categories", "BMS")
    assert zoho.category_tree(CATS)[1] == {"20"}


def test_product_row_keeps_all_details_and_main_picture_first():
    row = zoho.product_row(PLATED, "Nickels Strips > Nickel Strip Plated")
    assert row["image_doc_id"] == "4027527000000116648"
    assert row["sku"] == "PNPT4" and row["moq"] == 3 and row["hsn"] == "85079090" and row["unit"] == "kg"
    assert "Width: 8 mm" in row["description"] and "Nickel-plated strip for welding" in row["description"]
    assert library.zoho_image_urls(row) == [
        "https://www.arambhika.com/zimg/4027527000000116648/NPT4%20Nickel%20Strip%20Plated%201P%208x0.30%20mm%20Image.jpeg",
        "https://www.arambhika.com/zimg/4027527000000131119/NPT4%20%20Nickel%20Strip%20Plated%201P%208x0.30%20mm.jpg"]
    assert library.product_link(row) == "https://www.arambhika.com/product/nickel-strip-plated-1p-8x0-30-mm"
    assert library.product_link({**row, "visible": 0}) == ""


def test_sync_skips_and_removes_excluded_categories(monkeypatch):
    with db.connect() as c:  # a cell synced before this change must go
        c.execute("INSERT INTO products(id,name,category,updated_at) VALUES('old-cell','LFP 32700','LFP Cylindrical Cells','x')")
    products = [PLATED, _p("2", "LFP 32140", "11", "lfp-32140"), _p("3", "JBD BMS 4S", "20", "jbd-4s"),
                _p("4", "Cell Holder 18650 1x2", "31", "cell-holder-18650")]

    def handler(req: httpx.Request):
        if req.url.path.endswith("/categories"):
            return httpx.Response(200, json={"code": 0, "categories": CATS})
        return httpx.Response(200, json={"code": 0, "products": products, "page_context": {"has_more_page": False}})

    real = httpx.AsyncClient
    monkeypatch.setattr(zoho.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))

    async def tok():
        return "t"
    monkeypatch.setattr(zoho, "access_token", tok)
    assert asyncio.run(zoho.sync_products()) == 2
    with db.connect() as c:
        ids = {r[0] for r in c.execute("SELECT id FROM products")}
    assert ids == {"4027527000000070849", "4"}
    assert "Cells > LFP Cylindrical Cells (1)" in db.get_setting("kb_excluded_last")


def _save(row):
    cols = list(row)
    with db.connect() as c:
        c.execute(f"INSERT INTO products({','.join(cols)}) VALUES({','.join('?' * len(cols))})", tuple(row.values()))


def test_picture_caption_carries_its_own_link_and_wrong_links_get_fixed():
    _save(zoho.product_row(PLATED))
    _save(zoho.product_row({**PLATED, "product_id": "9", "name": "Nickel Strip Pure 1P 8x0.30 mm",
                            "url": "nickel-strip-pure-1p-8x0-30-mm", "document_id": "77", "document_name": "pure.jpg",
                            "documents": []}))
    ctx = core.Context(task="whatsapp", phone="919")
    out = asyncio.run(tools.send_product_picture({"product_id": "9"}, ctx))
    assert out["link"] == "https://www.arambhika.com/product/nickel-strip-pure-1p-8x0-30-mm"
    att = ctx.attachments[0]
    assert att["link"] == "https://www.arambhika.com/zimg/77/pure.jpg"
    assert att["caption"] == "*Nickel Strip Pure 1P 8x0.30 mm*\nhttps://www.arambhika.com/product/nickel-strip-pure-1p-8x0-30-mm"
    # A made-up link is replaced by the page of the product whose picture is going out.
    text, ch = replies.fix_links("Here:\nhttps://www.arambhika.com/product/pure-nickel-8mm", ctx.attachments)
    assert text == "Here:\nhttps://www.arambhika.com/product/nickel-strip-pure-1p-8x0-30-mm" and ch
    # Real links stay; a near-miss slug is corrected; an unknown one falls back to the home page.
    ok = "https://www.arambhika.com/product/nickel-strip-plated-1p-8x0-30-mm"
    assert replies.fix_links(ok + ".", [])[0] == ok + "."
    assert replies.fix_links("https://arambhika.com/product/nickel-strip-plated-1p-8x0-3-mm", [])[0] == ok
    assert replies.fix_links("https://www.arambhika.com/product/bms-4s", [])[0] == "https://www.arambhika.com"
    assert replies.fix_links("www.arambhika.com and https://www.arambhika.com/contact", [])[1] == []


SITEMAP = """<?xml version="1.0"?><urlset>
<url><loc>https://www.arambhika.com/category/tapes-general</loc></url>
<url><loc>https://www.arambhika.com/product/kapton-tape-25mmx30mtr</loc><image:image><image:loc>https://www.arambhika.com/zimg/4027527000002969120/image.png</image:loc></image:image></url>
<url><loc>https://www.arambhika.com/product/nickel-strip-plated-1p-8x0-30-mm</loc><image:image><image:loc>https://www.arambhika.com/zimg/4027527000000116648/NPT4%20Image.jpeg</image:loc></image:image></url>
</urlset>"""

KAPTON = {  # real shape: Zoho "url" is a random code that does not open on arambhika.com; picture only on the variant
    "product_id": "4027527000002878848", "name": "Kapton Tape - 25mmX30mtr", "category_id": "41", "url": "a01f0e52f9",
    "status": "active", "show_in_storefront": True, "document_id": "", "documents": [],
    "variants": [{"sku": "GKT001", "minimum_order_quantity": 12,
                  "documents": [{"document_id": "4027527000002969120", "file_name": "image.png", "attachment_order": 1}]}],
}


def test_links_and_pictures_follow_the_live_site(monkeypatch):
    hidden = _p("5", "PVC Tape - 18mmX25mtr (Premium)", "41", "x1")

    def handler(req: httpx.Request):
        if req.url.path.endswith("/categories"):
            return httpx.Response(200, json={"code": 0, "categories": CATS})
        if req.url.path.endswith("product-sitemap.xml"):
            return httpx.Response(200, text=SITEMAP)
        return httpx.Response(200, json={"code": 0, "products": [PLATED, KAPTON, hidden],
                                         "page_context": {"has_more_page": False}})

    real = httpx.AsyncClient
    monkeypatch.setattr(zoho.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))

    async def tok():
        return "t"
    monkeypatch.setattr(zoho, "access_token", tok)
    asyncio.run(zoho.sync_products())
    with db.connect() as c:
        rows = {r["id"]: dict(r) for r in c.execute("SELECT * FROM products")}
    k = rows["4027527000002878848"]
    assert library.product_link(k) == "https://www.arambhika.com/product/kapton-tape-25mmx30mtr"
    assert library.zoho_image_url(k) == "https://www.arambhika.com/zimg/4027527000002969120/image.png"
    assert library.zoho_image_url(rows["4027527000000070849"]).endswith("/zimg/4027527000000116648/NPT4%20Image.jpeg")
    assert library.product_link(rows["5"]) == ""  # no page on the site: no link rather than a broken one
    assert db.get_setting("kb_no_site_page") == "PVC Tape - 18mmX25mtr (Premium)"
    assert zoho.site_slug("Two-Part Silicone Potting Compound (1:1, Thermally Conductive Gel)") == \
        "two-part-silicone-potting-compound-1-1-thermally-conductive-gel"
