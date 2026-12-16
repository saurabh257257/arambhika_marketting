import asyncio
import io
import json
import subprocess
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from agent import adstyle, auth, config, db, studio, video, youtube


def _jpg(color=(60, 110, 80)) -> bytes:
    im = Image.new("RGB", (800, 600), "white")
    ImageDraw.Draw(im).rectangle((150, 200, 650, 400), fill=color)
    buf = io.BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def _setup():
    video.init()
    studio.init()
    config.set_values({"HEYGEN_API_KEY": "hg", "YOUTUBE_REFRESH_TOKEN": "rt"})
    db.set_setting("heygen_avatar_id", "av1")
    db.set_setting("heygen_voice_id", "vo1")
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,min_rate,status,description,updated_at,image_doc_id,image_name) "
                  "VALUES('p1','Nickel Strip 8 mm','Nickel','nickel',120,'active','Pure nickel',?,'doc1','n.jpg')", (db.iso(),))
        c.execute("INSERT INTO products(id,name,category,url,status,description,updated_at) "
                  "VALUES('p2','Cell Holder 18650','Holders','holder','active','Holder',?)", (db.iso(),))


def test_create_page_lists_products_and_brand(monkeypatch):
    from agent import web
    _setup()

    async def quota():
        return {"credits": 5, "label": "$5.00 left"}

    async def status(force=False):
        return {"ok": True, "problems": [], "channel": {"title": "Arambhika", "subscribers": "12"}}
    monkeypatch.setattr(video, "quota", quota)
    monkeypatch.setattr(youtube, "status", status)
    web._quota_cache.clear()

    async def choices(force=False):
        return ([{"id": "a_rahul", "name": "Rahul Business", "gender": "male", "image": "https://img/r.jpg", "tags": [],
                  "fit": 6, "cost_rank": 0, "cost": "about $0.50", "voice_name": ""}], [])
    monkeypatch.setattr(video, "heygen_choices", choices)
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        page = client.get("/videos/create").text
        assert "/static/brand/logo.png" in page and "www.arambhika.com" in page
        assert 'name="product_ids" value="p1"' in page and "Cell Holder 18650" in page and "/zimg/doc1/n.jpg" in page
        assert 'value="a_rahul"' in page and "Rahul Business" in page and '<option value="holders">Holders' in page
        assert 'data-cat="nickel"' in page
        for field in ('name="avatar_id"', 'name="name"', 'name="price"', 'name="script"', 'name="images"', 'name="hold"'):
            assert field in page
        assert client.get("/videos/library").status_code == 200
        page = client.get("/videos/schedule").text
        assert 'id="youtube"' in page and 'id="instagram"' in page and "Instagram is not connected yet" in page


def test_create_video_with_held_product_and_price(monkeypatch):
    from agent import web
    _setup()
    calls = []

    def handler(request: httpx.Request):
        path = request.url.path
        calls.append(path)
        if path.startswith("/zimg/doc1"):
            return httpx.Response(200, content=_jpg(), headers={"content-type": "image/jpeg"})
        if path == "/v3/avatars":
            body = json.loads(request.content)
            assert body["type"] == "prompt" and body["avatar_id"] == "av1" and len(body["reference_images"]) == 2
            assert "holding" in body["prompt"] and body["reference_images"][0]["type"] == "base64"
            return httpx.Response(200, json={"data": {"avatar_item": {"id": "look9", "status": "processing"}}})
        if path == "/v3/avatars/looks/look9":
            return httpx.Response(200, json={"data": {"id": "look9", "status": "completed",
                                                      "supported_api_engines": ["avatar_iv", "avatar_iii"]}})
        if path == "/v3/videos":
            body = json.loads(request.content)
            assert body["avatar_id"] == "look9" and body["engine"] == {"type": "avatar_iii"}
            assert body["script"] == "Price sirf 450 rupees per roll. WhatsApp karo."   # his own words stay
            return httpx.Response(200, json={"data": {"video_id": "hv1"}})
        raise AssertionError(request.url)

    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(studio.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(studio, "HOLD_POLL_SECONDS", 0)
    db.set_setting("heygen_engine", "auto")
    started = []
    monkeypatch.setattr(web, "_spawn", lambda coro: started.append(coro))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        r = client.post("/videos/create", data={"name": "Nickel Strip 8 mm", "price": "₹450 / roll",
                                                "script": "Price sirf 450 rupees per roll. WhatsApp karo.",
                                                "product_ids": ["p1"], "hold": "1"},
                        files=[("images", ("mine.png", _jpg((90, 90, 160)), "image/png"))], follow_redirects=False)
        assert r.status_code == 303 and "/videos/library" in r.headers["location"]
        vid = 1
        assert video.get(vid)["status"] == "making" and video.get(vid)["price"] == "₹450 / roll"
        asyncio.run(started[0])
        v = video.get(vid)
        assert v["status"] == "rendering" and v["hold_look"] == "look9", v["error"]
        assert json.loads(v["images"]) == ["p1.jpg", "up1.jpg"]   # product picture first, then his own
        assert "Making the presenter" not in client.get("/videos/library").text
        assert "HeyGen is making the video" in client.get("/videos/library").text


def test_held_look_failure_falls_back_to_presenter(monkeypatch):
    _setup()
    vid = studio.create("Cell Holder", "", "Strong holder. WhatsApp karo.", ["p2"], [_jpg()], True)

    def handler(request: httpx.Request):
        if request.url.path == "/v3/avatars":
            return httpx.Response(400, json={"error": {"message": "prompt avatars not on your plan"}})
        if request.url.path == "/v3/avatars/looks/av1":
            return httpx.Response(200, json={"data": {"id": "av1", "supported_api_engines": ["avatar_iii"]}})
        if request.url.path == "/v3/videos":
            assert json.loads(request.content)["avatar_id"] == "av1"
            return httpx.Response(200, json={"data": {"video_id": "hv2"}})
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    asyncio.run(studio.make(vid))
    v = video.get(vid)
    assert v["status"] == "rendering" and v["hold_look"] == "" and "not on your plan" in v["error"]


def test_schedule_youtube_posts_when_due_instagram_only_saved(monkeypatch):
    _setup()
    with db.connect() as c:
        vid = c.execute("INSERT INTO videos(day,product_name,title,description,tags,status,source,heygen_id,ad_status,"
                        "created_at,updated_at) VALUES('d','Nickel','Nickel #Shorts','D','[]','ready','custom','hv1',"
                        "'done',?,?)", (db.iso(), db.iso())).lastrowid
    video.ad_path(vid).parent.mkdir(parents=True, exist_ok=True)
    video.ad_path(vid).write_bytes(b"x" * 20000)
    uploaded = []

    async def fake_upload(path, title, description, tags, privacy):
        uploaded.append(path.name)
        return "yt7"
    monkeypatch.setattr(youtube, "upload", fake_upload)
    past = (db.now() - timedelta(minutes=5)).astimezone(config.TZ).strftime("%Y-%m-%dT%H:%M")
    future = (db.now() + timedelta(days=1)).astimezone(config.TZ).strftime("%Y-%m-%dT%H:%M")
    studio.add_post(vid, "youtube", past)
    studio.add_post(vid, "youtube", future)
    studio.add_post(vid, "instagram", past)
    with pytest.raises(ValueError):
        studio.add_post(9999, "youtube", past)
    asyncio.run(studio.run_due())
    assert uploaded == [f"ad-{vid}.mp4"] and video.ad_path(vid).exists()
    yt = studio.posts("youtube")
    assert sorted(p["status"] for p in yt) == ["posted", "scheduled"]
    assert studio.posts("instagram")[0]["status"] == "scheduled"
    assert video.get(vid)["youtube_id"] == "yt7"
    asyncio.run(studio.run_due())
    assert len(uploaded) == 1   # never posted twice


def test_ad_with_price_and_several_photos(tmp_path):
    try:
        ff = adstyle.ffmpeg_exe()
    except RuntimeError:
        pytest.skip("no ffmpeg")
    raw = tmp_path / "h.mp4"
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0xE6EAEF:s=360x640:r=25:d=3",
                    "-c:v", "libx264", "-preset", "ultrafast", str(raw)], check=True)
    plan = adstyle.Plan(product_name="Nickel Strip 8 mm", category="Nickel", photo=None, facts=[], captions=[],
                        duration=3, price="₹450 / roll", photos=[_jpg(), _jpg((150, 60, 60))],
                        presenter_crop=adstyle.HOLD_CROP)
    base, where, area = adstyle.draw_base_area(plan)
    assert where and area[1] > adstyle.PHOTO[1]   # price pill pushes the photo down
    out = tmp_path / "ad.mp4"
    asyncio.run(adstyle.render(plan, raw, tmp_path / "w", out))
    assert out.stat().st_size > 10000


def test_waiting_daily_scripts_removed_once():
    video.init()
    db.set_setting("video_daily", True)
    with db.connect() as c:
        c.execute("INSERT INTO videos(day,title,status,created_at,updated_at) VALUES('d','Old','script_ready',?,?)",
                  (db.iso(), db.iso()))
    db.set_setting("daily_scripts_off_done", False)
    studio.init()
    assert video.get(1)["status"] == "rejected" and db.get_setting("video_daily") is False
    db.set_setting("video_daily", True)   # he can turn it back on; not undone again
    studio.init()
    assert db.get_setting("video_daily") is True
