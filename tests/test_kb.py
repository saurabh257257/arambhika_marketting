from fastapi.testclient import TestClient

from agent import auth, brain, db, library, web


def login(client):
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    client.post("/login", data={"password": "abcdefghij"})


def add_product(pid="p1", name="Nickel Strip 8x0.30", doc="4027", img="NPT4 Image.jpeg"):
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,min_rate,status,updated_at,image_doc_id,image_name) "
                  "VALUES(?,?,?,?,?,?,?,?,?)", (pid, name, "Nickel Strip", "nickel-strip", 450, "active", db.iso(), doc, img))


def test_generic_details_add_edit_delete():
    with TestClient(web.app, base_url="https://testserver") as client:
        login(client)
        client.post("/kb/save", data={"title": "Where is the company located?", "body": "Noida"})
        with db.connect() as c:
            row = c.execute("SELECT * FROM kb WHERE title LIKE 'Where is%'").fetchone()
        assert row["kind"] == "faq" and row["active"] == 1
        assert "Noida" in client.get("/kb").text
        assert "Where is the company located?" in brain.knowledge_text()
        # Edit with "Use in replies" unticked: the hidden 0 is sent alone
        client.post("/kb/save", data={"id": row["id"], "kind": "faq", "title": "Location", "body": "Sector 63, Noida",
                                      "active": "0"})
        with db.connect() as c:
            row = c.execute("SELECT * FROM kb WHERE id=?", (row["id"],)).fetchone()
        assert row["title"] == "Location" and row["active"] == 0
        # Ticked again: browser sends hidden 0 then checkbox 1
        client.post("/kb/save", data={"id": row["id"], "kind": "faq", "title": "Location", "body": "Noida",
                                      "active": ["0", "1"]})
        with db.connect() as c:
            assert c.execute("SELECT active FROM kb WHERE id=?", (row["id"],)).fetchone()[0] == 1
        client.post(f"/kb/{row['id']}/delete")
        with db.connect() as c:
            assert c.execute("SELECT COUNT(*) FROM kb WHERE id=?", (row["id"],)).fetchone()[0] == 0


def test_product_notes_and_files():
    with TestClient(web.app, base_url="https://testserver") as client:
        login(client)
        add_product()
        page = client.get("/kb/products").text
        assert "Nickel Strip 8x0.30" in page and "/thumb/product/p1?v=" in page   # small cached picture
        client.post("/kb/products/p1/notes", data={"notes": "Minimum order 1 kg"})
        r = client.post("/kb/products/p1/files", data={"label": "Datasheet"},
                        files={"file": ("spec.pdf", b"%PDF-1.4 test", "application/pdf")})
        assert r.status_code == 200 and "File added" in r.text
        bad = client.post("/kb/products/p1/files", files={"file": ("run.exe", b"MZ", "application/octet-stream")})
        assert "Not added" in bad.text
        files = library.list_files("p1")
        assert [f["label"] for f in files] == ["Datasheet"]
        assert library.file_path(files[0]).read_bytes() == b"%PDF-1.4 test"
        got = client.get(f"/kb/files/{files[0]['id']}")
        assert got.status_code == 200 and got.content == b"%PDF-1.4 test"
        detail = client.get("/kb/products/p1").text
        assert "Minimum order 1 kg" in detail and "Datasheet" in detail
        lines = brain.product_lines([{"id": "p1", "name": "Nickel Strip 8x0.30", "category": "Nickel Strip",
                                      "min_rate": 450, "url": ""}])
        assert "Minimum order 1 kg" in lines and "Datasheet (PDF)" in lines
        client.post(f"/kb/files/{files[0]['id']}/delete")
        assert library.list_files("p1") == [] and not library.file_path(files[0]).exists()
        # Files are private: logged-out users are sent to login
        client.cookies.clear()
        assert client.get("/kb/products/p1", follow_redirects=False).status_code == 303


def test_youtube_page_shows_schedule():
    with TestClient(web.app, base_url="https://testserver") as client:
        login(client)
        db.set_setting("video_daily", True)
        with db.connect() as c:
            c.execute("INSERT INTO videos(day,title,status,created_at,updated_at) VALUES('2026-12-14','Cell holder',"
                      "'script_ready',?,?)", (db.iso(), db.iso()))
            c.execute("INSERT INTO videos(day,title,status,youtube_id,stats,created_at,updated_at) VALUES('2026-12-13',"
                      "'Nickel strip','published','abc123','{\"viewCount\":\"42\"}',?,?)", (db.iso(), db.iso()))
        page = client.get("/videos/library").text
        assert "Cell holder" not in page and "shorts/abc123" in page   # no daily scripts in the Library
        page = client.get("/videos/schedule").text
        assert "42 views" in page and "shorts/abc123" in page


def test_product_thumbnail_is_small_and_cached(monkeypatch):
    import io
    from PIL import Image
    from agent import thumbs
    big = io.BytesIO()
    Image.new("RGB", (2000, 1500), (200, 30, 30)).save(big, "JPEG")
    calls = []

    async def download(url):
        calls.append(url)
        return big.getvalue()
    monkeypatch.setattr(thumbs, "_download", download)
    with TestClient(web.app, base_url="https://testserver") as client:
        login(client)
        add_product()
        r = client.get("/thumb/product/p1")
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
        assert "max-age" in r.headers["cache-control"]
        assert max(Image.open(io.BytesIO(r.content)).size) <= thumbs.SIZE
        assert len(r.content) < len(big.getvalue()) / 5
        assert client.get("/thumb/product/p1").content == r.content
        assert calls == ["https://www.arambhika.com/zimg/4027/NPT4%20Image.jpeg"]   # downloaded once
        assert client.get("/thumb/product/nope").status_code == 404
        assert client.get("/thumb/avatar/nope").status_code == 404
