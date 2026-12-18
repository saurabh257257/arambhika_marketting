import asyncio
import io
import json
import subprocess

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from agent import auth, db, nonai, slideshow, studio, video, youtube


def _jpg(color=(60, 110, 160), size=(900, 700)) -> bytes:
    im = Image.new("RGB", size, "white")
    ImageDraw.Draw(im).rectangle((150, 200, size[0] - 150, size[1] - 200), fill=color)
    buf = io.BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def _setup():
    studio.init()
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,status,description,updated_at,image_doc_id,image_name) "
                  "VALUES('p1','Nickel Strip 8 mm','Nickel','nickel','active','Pure nickel',?,'doc1','n.jpg')", (db.iso(),))


def _probe(path) -> dict:
    """Duration, size and streams from `ffmpeg -i` (CI has ffmpeg from imageio-ffmpeg, but no ffprobe)."""
    import re
    err = subprocess.run([slideshow.ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr
    h, m, sec = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err).groups()
    size = re.search(r"Video: .*?(\d{3,4})x(\d{3,4})", err)
    return {"duration": int(h) * 3600 + int(m) * 60 + float(sec), "size": (int(size[1]), int(size[2])),
            "audio": "Audio:" in err}


def test_timing_never_over_30_seconds():
    assert slideshow.timing(4, 5) == (5.0, 22.0)
    per, total = slideshow.timing(12, 6)
    assert total <= 30 and per >= slideshow.MIN_PER
    assert slideshow.timing(1, 4) == (4.0, 6.0)


def test_frames_have_brand_strips_text_and_transitions(tmp_path):
    a, b = tmp_path / "a.jpg", tmp_path / "b.jpg"
    a.write_bytes(_jpg())
    b.write_bytes(_jpg((200, 140, 60), (500, 900)))
    job = {"slides": [{"path": str(a), "lines": ["Nickel Strip", "8 mm", ""]}, {"path": str(b), "lines": ["", "", ""]}],
           "per": 3}
    mid = slideshow.still(job, 2.0)
    assert mid.size == (1080, 1920)
    assert mid.getpixel((1070, 10)) == (255, 255, 255)                  # white top strip
    assert sum(mid.getpixel((10, 1900))) < 150                          # dark bottom strip
    assert len(slideshow.detail_card(["Nickel Strip", "8 mm", ""])) == 3  # card + 2 lines
    assert slideshow.detail_card(["", "", ""]) == []
    assert slideshow.still(job, 6.0).getpixel((540, 900)) == (255, 255, 255)   # flash into the end card
    push = slideshow.still(job, 3.0)                                    # 1 -> 2 slides in from the right
    assert push.tobytes() != slideshow.still(job, 2.7).tobytes()
    assert slideshow.still(job, 0.0).getpixel((540, 900)) == (255, 255, 255)   # opening flash


def test_render_makes_vertical_video_with_music(tmp_path):
    a = tmp_path / "a.jpg"
    a.write_bytes(_jpg())
    out = tmp_path / "out.mp4"
    job = {"out": str(out), "progress": str(tmp_path / "p.txt"), "per": 2,
           "music": str(nonai.MUSIC_DIR / "2-calm-factory.m4a"), "slides": [{"path": str(a), "lines": ["Hi", "", ""]}]}
    slideshow.render(job)
    info = _probe(out)
    assert info["audio"] and info["size"] == (1080, 1920)
    assert abs(info["duration"] - 4.0) < 0.2
    assert (tmp_path / "p.txt").read_text() == "100"


def test_built_in_tracks_exist_and_can_be_replaced():
    for t in nonai.tracks():
        assert nonai.track_path(t["key"]).exists() and not t["own"]
    assert nonai.track_path("nope") is None
    nonai.replace_track("3-tech-pulse", "mine.mp3", b"ID3" + b"x" * 100)
    assert nonai.track_path("3-tech-pulse").name == "3-tech-pulse.mp3"
    assert next(t for t in nonai.tracks() if t["key"] == "3-tech-pulse")["own"]
    nonai.reset_track("3-tech-pulse")
    assert nonai.track_path("3-tech-pulse").suffix == ".m4a"
    try:
        nonai.replace_track("3-tech-pulse", "x.exe", b"x")
        raise AssertionError("should refuse")
    except ValueError:
        pass


def test_non_ai_page_create_make_and_post(monkeypatch):
    from agent import web
    _setup()

    async def picture(pid, pic=0):
        return _jpg((90, 90, 90))
    monkeypatch.setattr(nonai, "_product_picture", picture)
    started, real_make = [], nonai.make
    monkeypatch.setattr(nonai, "make", lambda vid: started.append(vid) or asyncio.sleep(0))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        page = client.get("/videos/nonai").text
        assert "Non-AI Video" in page and "AI Video" in page and 'value="p1"' in page
        assert "Bright business" in page and "/videos/music/1-bright-business" in page and "no cost" in page
        assert client.get("/videos/music/1-bright-business").status_code == 200
        plan = [{"kind": "upload", "index": 0, "lines": ["My own photo", "Made in Noida", ""]},
                {"kind": "product", "id": "p1", "lines": ["Nickel Strip 8 mm", "99.6% pure", "For 18650 packs"]}]
        r = client.post("/videos/nonai", data={"plan": json.dumps(plan), "per": "3", "music": "4-warm-acoustic",
                                               "title": "", "description": "", "hashtags": ""},
                        files=[("images", ("a.jpg", _jpg(), "image/jpeg"))])
        assert r.status_code == 200 and r.json()["go"].startswith("/videos/library")
        bad = client.post("/videos/nonai", data={"plan": "[]"})
        assert bad.status_code == 400 and "picture" in bad.json()["error"]
    vid = started[0]
    v = video.get(vid)
    assert v["source"] == "slides" and v["status"] == "making" and v["music"] == "4-warm-acoustic" and v["per"] == "3"
    assert json.loads(v["product_ids"]) == ["p1"] and v["product_name"] == "My own photo"
    assert video.images_dir(vid).joinpath("up1.jpg").exists()

    asyncio.run(real_make(vid))
    v = video.get(vid)
    assert v["status"] == "ready" and v["ad_status"] == "done", v["error"]
    assert video.library_file(vid) == video.ad_path(vid)
    assert abs(_probe(video.ad_path(vid))["duration"] - 8.0) < 0.2   # 2 x 3 s + 2 s end card
    assert v["title"].endswith("#Shorts") and "93155 45821" in v["description"] and "Shorts" in json.loads(v["tags"])
    assert json.loads(v["images"]) == ["up1.jpg", "p2.jpg"]

    sent = {}

    async def fake_upload(path, title, description, tags, privacy):
        sent.update(path=path.name)
        return "yt9"
    monkeypatch.setattr(youtube, "upload", fake_upload)
    asyncio.run(video.publish(vid))
    assert sent["path"] == f"ad-{vid}.mp4" and video.get(vid)["youtube_id"] == "yt9"


def test_failed_picture_video_can_be_tried_again_and_restart_resumes(monkeypatch):
    from agent import web
    _setup()
    with db.connect() as c:
        vid = c.execute("INSERT INTO videos(day,product_name,status,source,slides,created_at,updated_at) "
                        "VALUES('d','X','making','slides','[]',?,?)", (db.iso(), db.iso())).lastrowid
    studio.restart_cleanup()
    assert video.get(vid)["status"] == "making" and nonai.pending() == [vid]
    asyncio.run(nonai.make(vid))
    assert video.get(vid)["status"] == "failed"
    started = []
    monkeypatch.setattr(nonai, "make", lambda v: started.append(v) or asyncio.sleep(0))
    monkeypatch.setattr(nonai, "pending", lambda: [])
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        assert "Try again" in client.get("/videos/library").text
        client.post(f"/videos/{vid}/retry")
        assert client.get(f"/videos/{vid}/progress").json()["status"] == "making"
    assert started == [vid]


def test_library_filter_ai_and_non_ai_videos():
    from agent import web
    _setup()
    with db.connect() as c:
        for name, source in [("Picture one", "slides"), ("Presenter one", "custom"), ("Daily one", "")]:
            c.execute("INSERT INTO videos(day,product_name,status,source,slides,video_url,created_at,updated_at) "
                      "VALUES('d',?,'ready',?,'[]','https://x/v.mp4',?,?)", (name, source, db.iso(), db.iso()))
    rows = studio.library_rows()
    assert rows["counts"] == {"": 3, "ai": 2, "nonai": 1}
    assert [v["product_name"] for v in studio.library_rows("nonai")["done"]] == ["Picture one"]
    assert {v["product_name"] for v in studio.library_rows("ai")["done"]} == {"Presenter one", "Daily one"}
    assert len(studio.library_rows("bogus")["done"]) == 3
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        page = client.get("/videos/library?kind=nonai").text
        assert "Picture one" in page and "Presenter one" not in page and 'href="/videos/library?kind=ai"' in page
        page = client.get("/videos/library").text
        assert "Picture one" in page and "Presenter one" in page and "Non-AI video" in page
