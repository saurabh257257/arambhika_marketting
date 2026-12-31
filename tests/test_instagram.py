"""Instagram Reels: the API calls, the caption, and posting from the schedule after YouTube."""
import asyncio
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from agent import autovideo, config, db, instagram, studio, video, web, youtube

REAL_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def ready(monkeypatch):
    studio.init()
    autovideo.init()
    instagram.forget_cache()
    monkeypatch.setattr(instagram, "POLL_SECONDS", 0)
    monkeypatch.setattr(instagram, "TRY_WAIT", 0)
    db.set_setting("login_required", False)


def _connect():
    config.set_values({"INSTAGRAM_ACCESS_TOKEN": "igtok"})


def _video(title="Nickel #Shorts"):
    with db.connect() as c:
        vid = c.execute("INSERT INTO videos(day,product_name,title,description,tags,status,source,ad_status,created_at,"
                        "updated_at) VALUES('d','Nickel',?,'Good strip','[\"Shorts\",\"NickelStrip\"]','ready','custom',"
                        "'done',?,?)", (title, db.iso(), db.iso())).lastrowid
    video.ad_path(vid).parent.mkdir(parents=True, exist_ok=True)
    video.ad_path(vid).write_bytes(b"x" * 20000)
    return vid


def _when(**delta):
    return (db.now() + timedelta(**delta)).astimezone(config.TZ).strftime("%Y-%m-%dT%H:%M")


def _meta(monkeypatch, states=("IN_PROGRESS", "FINISHED"), accounts=1, permalink=True, error=None):
    calls, states = [], list(states)

    def handler(req):
        calls.append(req)
        path = req.url.path
        if error:
            return httpx.Response(400, json={"error": error})
        if path.endswith("/assigned_instagram_accounts"):
            return httpx.Response(200, json={"data": [{"id": f"17{i}", "username": f"acc{i}"} for i in range(accounts)]})
        if req.url.host == "rupload.facebook.com":
            return httpx.Response(200, json={"success": True})
        if path.endswith("/media"):
            return httpx.Response(200, json={"id": "box1"})
        if path.endswith("/box1"):
            return httpx.Response(200, json={"status_code": states.pop(0), "status": "why"})
        if path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "m1"})
        if path.endswith("/m1"):
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/abc/"}) if permalink \
                else httpx.Response(500, json={})
        return httpx.Response(404, json={})
    monkeypatch.setattr(instagram.httpx, "AsyncClient",
                        lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler)))
    return calls


def _fake_posts(monkeypatch):
    sent = []

    async def yt(path, title, description, tags, privacy):
        sent.append("youtube")
        return "yt7"

    async def ig(path, text):
        sent.append(("instagram", path.name, text))
        return "https://www.instagram.com/reel/abc/"
    monkeypatch.setattr(youtube, "upload", yt)
    monkeypatch.setattr(instagram, "post_reel", ig)
    return sent


def test_caption():
    tags = ["Shorts", "A", "B", "C", "D", "E", "F"]
    text = instagram.caption("Nickel strip #Shorts", "Good strip\n\n#Shorts #Nickel", tags)
    assert text == "Nickel strip\n\nGood strip\n\n#A #B #C #D #E"
    assert len(instagram.caption("T", "x" * 5000, tags)) <= instagram.CAPTION_MAX


def test_post_reel_calls(monkeypatch, tmp_path):
    _connect()
    f = tmp_path / "v.mp4"
    f.write_bytes(b"video")
    calls = _meta(monkeypatch)
    assert asyncio.run(instagram.post_reel(f, "hello")) == "https://www.instagram.com/reel/abc/"
    up = next(c for c in calls if c.url.host == "rupload.facebook.com")
    assert up.headers["authorization"] == "OAuth igtok" and up.headers["file_size"] == "5" and up.content == b"video"
    box = next(c for c in calls if c.url.path.endswith("/media"))
    assert parse_qs(box.content.decode())["thumb_offset"] == ["1500"]   # the first frame is not a good cover
    assert sum(c.url.path.endswith("/media_publish") for c in calls) == 1
    assert not any("igtok" in str(c.url) for c in calls)   # the token never goes in an address
    _meta(monkeypatch, permalink=False)                       # posted, only the link is missing: not a failure
    assert asyncio.run(instagram.post_reel(f, "hello")) == "m1"


def test_post_reel_failures(monkeypatch, tmp_path):
    f = tmp_path / "v.mp4"
    f.write_bytes(b"video")
    with pytest.raises(RuntimeError, match="not connected"):
        asyncio.run(instagram.post_reel(f, "x"))
    _connect()
    for states, why in ((["ERROR"] * 3, "could not process"), (["IN_PROGRESS"] * 5, "too long")):
        calls = _meta(monkeypatch, states=states)
        with pytest.raises(RuntimeError, match=why):
            asyncio.run(instagram.post_reel(f, "x"))
        assert not any(c.url.path.endswith("/media_publish") for c in calls)
    instagram.forget_cache()
    _meta(monkeypatch, accounts=2)
    with pytest.raises(RuntimeError, match="several"):
        asyncio.run(instagram.post_reel(f, "x"))
    _meta(monkeypatch, error={"code": 190, "message": "expired"})
    with pytest.raises(RuntimeError, match="Paste a new Instagram token"):
        asyncio.run(instagram.post_reel(f, "x"))


def test_failed_upload_is_tried_again_and_says_why(monkeypatch, tmp_path):
    _connect()
    f = tmp_path / "v.mp4"
    f.write_bytes(b"video")

    def run(bad):
        """The first `bad` uploads are refused the way Meta's upload server does it."""
        calls = _meta(monkeypatch, states=["FINISHED"] * 3)
        client, left = instagram.httpx.AsyncClient, [bad]

        def make(**kw):
            c = client(**kw)
            real = c.post

            async def post(url, **k):
                if "rupload" in url and left[0]:
                    left[0] -= 1
                    return httpx.Response(400, json={"debug_info": {"type": "ProcessingFailedError", "message": "bad part"}})
                return await real(url, **k)
            c.post = post
            return c
        monkeypatch.setattr(instagram.httpx, "AsyncClient", make)
        return calls
    calls = run(2)
    assert asyncio.run(instagram.post_reel(f, "hello")).startswith("https://")
    boxes = [parse_qs(c.content.decode()) for c in calls if c.url.path.endswith("/media")]
    assert ["thumb_offset" in b for b in boxes] == [True, True, False]
    assert sum(c.url.path.endswith("/media_publish") for c in calls) == 1        # never public twice
    calls = run(3)
    with pytest.raises(RuntimeError, match="ProcessingFailedError bad part"):
        asyncio.run(instagram.post_reel(f, "hello"))
    assert not any(c.url.path.endswith("/media_publish") for c in calls)


def test_youtube_post_also_goes_on_instagram_once(monkeypatch):
    _connect()
    config.set_values({"YOUTUBE_REFRESH_TOKEN": "r"})
    sent = _fake_posts(monkeypatch)
    vid = _video()
    studio.add_post(vid, "youtube", _when(minutes=-5))
    asyncio.run(studio.run_due())
    assert sent == ["youtube", ("instagram", f"ad-{vid}.mp4", "Nickel\n\nGood strip\n\n#NickelStrip")]
    post = studio.posts("instagram")[0]
    assert post["status"] == "posted" and post["result"].startswith("https://www.instagram.com/")
    studio.add_post(vid, "youtube", _when(minutes=-5))
    asyncio.run(studio.run_due())
    assert sum(s != "youtube" for s in sent) == 1


@pytest.mark.parametrize("key,value", [("instagram_mirror", False), ("youtube_privacy", "unlisted")])
def test_no_mirror_when_off_or_not_public(monkeypatch, key, value):
    _connect()
    config.set_values({"YOUTUBE_REFRESH_TOKEN": "r"})
    db.set_setting(key, value)
    sent = _fake_posts(monkeypatch)
    studio.add_post(_video(), "youtube", _when(minutes=-5))
    asyncio.run(studio.run_due())
    assert sent == ["youtube"] and studio.posts("instagram") == []


def test_old_saved_plans_do_not_all_post_on_connecting(monkeypatch):
    sent = _fake_posts(monkeypatch)
    studio.add_post(_video(), "instagram", _when(days=-3))
    asyncio.run(studio.run_due())
    assert studio.posts("instagram")[0]["status"] == "scheduled"
    _connect()
    asyncio.run(studio.run_due())
    assert sent == [] and studio.posts("instagram")[0]["status"] == "failed"


def test_kill_switch_and_failure(monkeypatch):
    _connect()
    sent = _fake_posts(monkeypatch)
    studio.add_post(_video(), "instagram", _when(minutes=-5))
    db.set_setting("kill_switch", True)
    asyncio.run(studio.run_due())
    assert sent == [] and studio.posts("instagram")[0]["status"] == "scheduled"
    db.set_setting("kill_switch", False)

    async def broken(path, text):
        raise RuntimeError("no luck")
    monkeypatch.setattr(instagram, "post_reel", broken)
    asyncio.run(studio.run_due())
    post = studio.posts("instagram")[0]
    assert post["status"] == "failed" and "no luck" in post["result"]


def test_pages(monkeypatch):
    _meta(monkeypatch)
    page = TestClient(web.app).get("/videos/schedule").text
    assert "Instagram is not connected yet" in page
    _connect()
    client = TestClient(web.app)
    page = client.get("/videos/schedule").text
    assert "@acc0" in page and "Instagram is not connected yet" not in page
    assert "Instagram token" in client.get("/keys").text
    assert "@acc0" in client.post("/keys/test/instagram").text
    client.post("/videos/instagram/mirror", data={})
    assert db.get_setting("instagram_mirror") is False
    client.post("/videos/instagram/mirror", data={"on": "1"})
    assert db.get_setting("instagram_mirror") is True
