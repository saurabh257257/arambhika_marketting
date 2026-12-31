import io

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from agent import auth, cardmaker, db, library


def _jpg(size=(800, 600)) -> bytes:
    im = Image.new("RGB", size, "white")
    ImageDraw.Draw(im).rectangle((100, 100, size[0] - 100, size[1] - 100), fill=(60, 110, 160))
    buf = io.BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def _client():
    from agent import web
    db.set_setting("login_required", False)
    return TestClient(web.app)


def _product():
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,status,description,updated_at) "
                  "VALUES('p1','Nickel Strip Plated 2P(32650)','Nickel Strip','nickel-2p','active',"
                  "'<p>46.5x0.15 mm &amp; CD 34.5</p><p>More text</p>',?)", (db.iso(),))


def test_render_sizes_and_frames():
    for fmt, h in (("portrait", 1350), ("square", 1080), ("shorts", 1920)):
        for frame in ("teal", "gold", "none"):
            png = cardmaker.render("Nickel Strip Plated 2P(32650) " * 4, "46.5x0.15 mm | CD 34.5", _jpg(), fmt, frame)
            im = Image.open(io.BytesIO(png))
            assert im.format == "PNG" and im.size == (1080, h)
    teal = Image.open(io.BytesIO(cardmaker.render("A", "", None, "square", "teal"))).convert("RGB")
    assert teal.getpixel((21, 540)) == cardmaker.FRAME_COLOR["teal"]
    plain = Image.open(io.BytesIO(cardmaker.render("A", "", None, "square", "none"))).convert("RGB")
    assert plain.getpixel((21, 540)) == (255, 255, 255)


def test_bad_photo_and_unknown_options_do_not_break():
    png = cardmaker.render("T", "D", b"not a picture", "huge", "pink")
    assert Image.open(io.BytesIO(png)).size == (1080, 1350)


def test_details_from_description():
    assert cardmaker.details_from("<p>46.5x0.15 mm &amp; CD 34.5</p><p>x</p>") == "46.5x0.15 mm & CD 34.5"
    assert len(cardmaker.details_from("word " * 100)) <= cardmaker.SUB_MAX
    assert cardmaker.details_from("") == ""


def test_page_lists_knowledge_base_products():
    _product()
    r = _client().get("/images/card?pid=p1")
    assert r.status_code == 200
    assert "Nickel Strip Plated 2P(32650)" in r.text and "46.5x0.15 mm &amp; CD 34.5" in r.text
    assert 'href="/images/card" class="n-images on"' in r.text   # its own tab in the main menu, after Videos
    assert r.text.index('class="n-youtube') < r.text.index('class="n-images')
    assert '<nav class="sub-nav"' not in r.text


def test_render_and_save_with_own_photo():
    _product()
    c = _client()
    form = {"pid": "p1", "title": "Nickel Strip", "details": "8 mm", "fmt": "square", "frame": "gold"}
    r = c.post("/images/card/render", data=form, files={"photo": ("a.jpg", _jpg(), "image/jpeg")})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(r.content)).size == (1080, 1080)
    r = c.post("/images/card/save", data=form, files={"photo": ("a.jpg", _jpg(), "image/jpeg")})
    assert r.status_code == 200 and r.json()["ok"]
    files = library.list_files("p1")
    assert len(files) == 1 and files[0]["mime"] == "image/png" and files[0]["label"].startswith("Product card")


def test_save_needs_a_product():
    r = _client().post("/images/card/save", data={"title": "x"})
    assert r.status_code == 400
