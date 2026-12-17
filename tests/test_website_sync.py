"""Products from arambhika.com: Cells/BMS left out, full details, real page links and photos."""
import asyncio
import json

import httpx

from agent import config, core, db, library, replies, tools, website, zoho


def page(name, category, sku, price, images, desc, stock="InStock", faq=()):
    graph = [{"@type": "Product", "name": name, "sku": sku, "category": category, "description": desc,
              "image": images, "brand": {"@type": "Brand", "name": "Arambhika"},
              "offers": {"@type": "Offer", "price": str(price), "availability": f"https://schema.org/{stock}"}},
             {"@type": "FAQPage", "mainEntity": [{"name": q, "acceptedAnswer": {"text": a}} for q, a in faq]}]
    return f'<html><script type="application/ld+json">{json.dumps({"@graph": graph})}</script></html>'


PLATED = page("Nickel Strip Plated 1P 8x0.30 mm", "Nickel Strip Plated", "PNPT4", 490,
              ["https://www.arambhika.com/zimg/4027527000000116648/NPT4%20Image.jpeg",
               "https://www.arambhika.com/zimg/4027527000000131119/NPT4.jpg"],
              "Nickel Strip Plated 1P 8x0.30 mm Type: Single strip (1P) Width: 8 mm Thickness: 0.30 mm. "
              "Rs 490 per KG. Minimum order 3 KG.", "OutOfStock",
              [("Which welding method suits it?", "A 0.30 mm strip is suited to laser welding.")])
PAGES = {
    "nickel-strip-plated-1p-8x0-30-mm": PLATED,
    "kapton-tape-25mmx30mtr": page("Kapton Tape - 25mmX30mtr", "Tapes General Use", "GKT001", 128,
                                   ["https://www.arambhika.com/zimg/4027527000002969120/image.png"],
                                   "Kapton tape. Rs 128 per Pcs. Minimum order 12 Pcs."),
    "cell-holder-18650-1x2": page("Cell Holder 18650 1x2", "Cell Holder General Use", "CH1", 1.5,
                                  ["https://www.arambhika.com/assets/logo.png"], "Rs 1.5 per Pcs."),
    "daly-lfp-8s-20amp-hardware-bms": page("DALY LFP 8S 20Amp Hardware BMS", "BMS", "B1", 407, [], "Rs 407 per Pcs."),
    "cbak-lfp-cell-32140-15-ah-ev": page("CBAK LFP Cell 32140", "LFP Cylindrical Cells", "C1", 365, [], "x"),
    "ganfeng-206ah-prismatic-cell": page("Ganfeng 206Ah", "Prismatic Cells", "C2", 4700, [], "x"),
}
REAL_CLIENT = httpx.AsyncClient
SITEMAP = "<urlset>" + "<url><loc>https://www.arambhika.com/category/bms</loc></url>" + "".join(
    f"<url><loc>https://www.arambhika.com/product/{s}</loc></url>" for s in PAGES) + "</urlset>"


def fake_site(monkeypatch, pages=PAGES):
    def handler(req: httpx.Request):
        path = req.url.path
        if path == "/product-sitemap.xml":
            return httpx.Response(200, text=SITEMAP)
        slug = path.rsplit("/", 1)[-1]
        return httpx.Response(200, text=pages[slug]) if slug in pages else httpx.Response(404, text="")
    monkeypatch.setattr(website.httpx, "AsyncClient",
                        lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler), **kw))


def rows():
    with db.connect() as c:
        return {r["url"]: dict(r) for r in c.execute("SELECT * FROM products")}


def test_excluded_categories_by_whole_name():
    assert website.excluded("BMS") and website.excluded("LFP Cylindrical Cells") and website.excluded("Prismatic Cells")
    assert not website.excluded("Cell Holder General Use") and not website.excluded("Nickel Strip Pure")


def test_refresh_takes_everything_from_the_site_and_leaves_out_cells_and_bms(monkeypatch):
    with db.connect() as c:  # an old Zoho row with a broken address and a cell must both go
        c.execute("INSERT INTO products(id,name,category,url,updated_at) VALUES('z1','Kapton','Tapes','a01f0e52f9','x')")
        c.execute("INSERT INTO products(id,name,category,updated_at) VALUES('old-cell','LFP 32700','LFP Cylindrical Cells','x')")
    fake_site(monkeypatch)
    assert asyncio.run(website.sync_products()) == 3
    r = rows()
    assert set(r) == {"nickel-strip-plated-1p-8x0-30-mm", "kapton-tape-25mmx30mtr", "cell-holder-18650-1x2"}
    p = r["nickel-strip-plated-1p-8x0-30-mm"]
    assert (p["sku"], p["min_rate"], p["unit"], p["moq"], p["stock"]) == ("PNPT4", 490, "kg", 3, 0)
    assert "Width: 8 mm" in p["description"] and "laser welding" in p["description"]
    assert library.product_link(p) == "https://www.arambhika.com/product/nickel-strip-plated-1p-8x0-30-mm"
    assert library.zoho_image_urls(p)[0] == "https://www.arambhika.com/zimg/4027527000000116648/NPT4%20Image.jpeg"
    assert library.zoho_image_url(r["cell-holder-18650-1x2"]) == ""  # the site's logo placeholder is not a photo
    assert library.product_link(r["kapton-tape-25mmx30mtr"]) == "https://www.arambhika.com/product/kapton-tape-25mmx30mtr"
    assert db.get_setting("kb_excluded_last") == "BMS (1), LFP Cylindrical Cells (1), Prismatic Cells (1)"


def test_zoho_id_is_kept_so_notes_and_files_stay(monkeypatch):
    config.set_values({"ZOHO_REFRESH_TOKEN": "r"})

    async def zp():
        return [{"product_id": "4027527000000070849", "name": "Nickel Strip Plated 1P 8x0.30 mm", "overall_stock": 7,
                 "url": "nickel-strip-plated-1p-8x0-30-mm", "variants": [{"hsn_or_sac": "85079090"}]}]
    monkeypatch.setattr(zoho, "fetch_products", zp)
    fake_site(monkeypatch)
    asyncio.run(website.sync_products())
    p = rows()["nickel-strip-plated-1p-8x0-30-mm"]
    assert (p["id"], p["stock"], p["hsn"]) == ("4027527000000070849", 7, "85079090")
    assert rows()["kapton-tape-25mmx30mtr"]["id"] == "web-kapton-tape-25mmx30mtr"


def test_bad_site_moment_does_not_wipe_the_list(monkeypatch):
    fake_site(monkeypatch)
    asyncio.run(website.sync_products())
    fake_site(monkeypatch, {})  # every page fails
    asyncio.run(website.sync_products())
    assert len(rows()) == 3


def test_picture_caption_carries_its_own_link_and_wrong_links_get_fixed(monkeypatch):
    fake_site(monkeypatch)
    asyncio.run(website.sync_products())
    ctx = core.Context(task="whatsapp", phone="919")
    out = asyncio.run(tools.send_product_picture({"product_id": "web-kapton-tape-25mmx30mtr"}, ctx))
    page_link = "https://www.arambhika.com/product/kapton-tape-25mmx30mtr"
    assert out["link"] == page_link
    assert ctx.attachments[0]["link"] == "https://www.arambhika.com/zimg/4027527000002969120/image.png"
    assert ctx.attachments[0]["caption"] == f"*Kapton Tape - 25mmX30mtr*\n{page_link}"
    # The old broken Zoho address is replaced by the page of the product whose picture goes out.
    assert replies.fix_links("See https://www.arambhika.com/product/a01f0e52f9", ctx.attachments)[0] == f"See {page_link}"
    ok = "https://www.arambhika.com/product/nickel-strip-plated-1p-8x0-30-mm"
    assert replies.fix_links(ok + ".", [])[0] == ok + "."
    assert replies.fix_links("https://arambhika.com/product/nickel-strip-plated-1p-8x0-3-mm", [])[0] == ok
    assert replies.fix_links("https://www.arambhika.com/product/bms-4s", [])[0] == "https://www.arambhika.com"
    assert replies.fix_links("www.arambhika.com and https://www.arambhika.com/contact.html", [])[1] == []
    assert zoho.site_slug("Two-Part Silicone Potting Compound (1:1, Thermally Conductive Gel)") == \
        "two-part-silicone-potting-compound-1-1-thermally-conductive-gel"
