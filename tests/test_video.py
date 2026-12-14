import asyncio
import json

import httpx

from agent import config, db, video, youtube


def test_video_flow(monkeypatch, claude):
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg"})
    db.set_setting("heygen_avatar_id", "av1")
    db.set_setting("heygen_voice_id", "vo1")
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,min_rate,status,description,updated_at) "
                  "VALUES('p1','Nickel Strip 0.15mm','Nickel','nickel-strip',120,'active','Pure nickel',?)", (db.iso(),))

    script = {"product_id": "p1", "title": "Pure nickel strip #Shorts", "script": "Hello", "description": "Link",
              "tags": ["nickel"]}
    fake = claude([("recent_videos", {}), ("get_product", {"product_id": "p1"})], [("video_script", script)])

    calls = []

    def handler(request: httpx.Request):
        calls.append(request.url.path)
        if request.url.path == "/v2/video/generate":
            body = json.loads(request.content)
            assert body["dimension"] == {"width": 1080, "height": 1920}
            assert body["video_inputs"][0]["voice"]["input_text"] == "Hello"
            return httpx.Response(200, json={"error": None, "data": {"video_id": "hv1"}})
        if request.url.path == "/v1/video_status.get":
            return httpx.Response(200, json={"data": {"status": "completed", "video_url": "https://cdn.example/v.mp4"}})
        if request.url.host == "cdn.example":
            return httpx.Response(200, content=b"mp4data")
        raise AssertionError(request.url)

    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))

    uploaded = {}

    async def fake_upload(path, title, description, tags, privacy):
        uploaded.update(title=title, size=path.stat().st_size, privacy=privacy)
        return "yt123"
    monkeypatch.setattr(youtube, "upload", fake_upload)

    vid = asyncio.run(video.make_script())
    assert video.get(vid)["status"] == "script_ready"
    assert video.get(vid)["product_id"] == "p1"
    # the agent saw the product details from its tool call
    assert "Nickel Strip 0.15mm" in json.dumps(fake.requests[1]["messages"][-1]["content"])
    asyncio.run(video.render(vid))
    assert video.get(vid)["status"] == "rendering"
    asyncio.run(video.poll_rendering())
    assert video.get(vid)["status"] == "ready"
    asyncio.run(video.publish(vid))
    v = video.get(vid)
    assert v["status"] == "published" and v["youtube_id"] == "yt123"
    assert uploaded == {"title": "Pure nickel strip #Shorts", "size": 7, "privacy": "public"}


FAKE_AVATARS = [
    {"avatar_id": "a_anna", "avatar_name": "Anna in Office", "gender": "female", "preview_image_url": "https://img/a.jpg",
     "preview_video_url": "https://vid/a.mp4", "premium": False, "tags": [], "default_voice_id": "v_jenny"},
    {"avatar_id": "a_rahul", "avatar_name": "Rahul Business Suit", "gender": "male", "preview_image_url": "https://img/r.jpg",
     "preview_video_url": "https://vid/r.mp4", "premium": False, "tags": ["AVATAR_IV"], "default_voice_id": "v_prabhat"},
    {"avatar_id": "a_tom", "avatar_name": "Tom Casual", "gender": "male", "preview_image_url": "https://img/t.jpg",
     "preview_video_url": "", "premium": True, "tags": [], "default_voice_id": ""},
    {"avatar_id": "a_leo", "avatar_name": "Leo", "gender": "male", "preview_image_url": "https://img/l.jpg",
     "preview_video_url": "", "premium": False, "tags": [], "default_voice_id": "v_kunal"},
]
FAKE_VOICES = [
    {"voice_id": "v_jenny", "name": "Jenny", "language": "English", "gender": "Female", "preview_audio": "https://a/j.mp3"},
    {"voice_id": "v_prabhat", "name": "Prabhat - Professional", "language": "English", "gender": "Male", "preview_audio": "https://a/p.mp3"},
    {"voice_id": "v_kunal", "name": "Kunal", "language": "English", "gender": "male", "preview_audio": "https://a/k.mp3"},
    {"voice_id": "v_guy", "name": "Guy", "language": "English", "gender": "male", "preview_audio": ""},
    {"voice_id": "v_madhur", "name": "Madhur", "language": "Hindi", "gender": "male", "preview_audio": "https://a/m.mp3"},
]


def fake_heygen(monkeypatch):
    def handler(request: httpx.Request):
        if request.url.path == "/v2/avatars":
            return httpx.Response(200, json={"error": None, "data": {"avatars": FAKE_AVATARS, "talking_photos": []}})
        if request.url.path == "/v2/voices":
            return httpx.Response(200, json={"error": None, "data": {"voices": FAKE_VOICES}})
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    video._choices_cache.clear()


def test_heygen_choices_put_indian_men_first(monkeypatch):
    config.set_values({"HEYGEN_API_KEY": "hg"})
    fake_heygen(monkeypatch)
    avatars, voices = asyncio.run(video.heygen_choices())
    assert [a["id"] for a in avatars if a["suggested"]] == ["a_rahul", "a_leo"]
    assert avatars[0]["id"] == "a_rahul" and avatars[0]["voice_name"] == "Prabhat - Professional"
    assert {v["id"] for v in voices if v["suggested"]} == {"v_prabhat", "v_kunal", "v_madhur"}
    assert voices[-1]["id"] == "v_jenny"
    assert not video._has("Ravindra", ("ravi",))  # whole names only


def test_video_setup_page_saves_choice(monkeypatch):
    from fastapi.testclient import TestClient
    from agent import auth, web
    config.set_values({"HEYGEN_API_KEY": "hg"})
    fake_heygen(monkeypatch)
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        page = client.get("/videos/setup").text
        assert "Pick the presenter" in page and "Rahul Business Suit" in page and "https://a/p.mp3" in page
        r = client.post("/videos/setup", data={"heygen_avatar_id": "a_rahul", "heygen_voice_id": "v_prabhat",
                                                "video_language": "English", "_avshow": "suggested"})
        assert r.status_code == 200
        assert db.get_setting("heygen_avatar_id") == "a_rahul" and db.get_setting("heygen_voice_id") == "v_prabhat"
        assert "Rahul Business Suit" in client.get("/videos/setup").text.split("Now using:")[1][:200]


def test_default_presenter_and_720_fallback(monkeypatch):
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg"})
    db.set_setting("heygen_avatar_id", "")
    db.set_setting("heygen_voice_id", "")
    with db.connect() as c:
        c.execute("INSERT INTO videos(day,title,script,status,created_at,updated_at) VALUES('d','T','Hi','script_ready',?,?)",
                  (db.iso(), db.iso()))
    sizes = []

    def handler(request: httpx.Request):
        if request.url.path == "/v2/avatars":
            return httpx.Response(200, json={"data": {"avatars": FAKE_AVATARS}})
        if request.url.path == "/v2/voices":
            return httpx.Response(200, json={"data": {"voices": FAKE_VOICES}})
        if request.url.path == "/v2/video/generate":
            body = json.loads(request.content)
            sizes.append(body["dimension"]["width"])
            assert body["video_inputs"][0]["character"]["avatar_id"] == "a_rahul"
            assert body["video_inputs"][0]["voice"]["voice_id"] == "v_prabhat"
            if body["dimension"]["width"] == 1080:
                return httpx.Response(400, json={"error": {"code": "x", "message": "Resolution not allowed on your plan"}})
            return httpx.Response(200, json={"error": None, "data": {"video_id": "hv9"}})
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    video._choices_cache.clear()
    asyncio.run(video.render(1))
    assert sizes == [1080, 720]
    assert video.get(1)["status"] == "rendering" and video.get(1)["heygen_id"] == "hv9"
    assert db.get_setting("heygen_avatar_id") == "a_rahul"


def test_youtube_code_from_pasted_address():
    assert youtube.code_from("http://localhost/?state=x&code=4/0AbC-d_e&scope=a%20b") == "4/0AbC-d_e"
    assert youtube.code_from(" 4/0Xyz ") == "4/0Xyz"
    assert "youtube.force-ssl" in youtube.auth_url() and "access_type=offline" in youtube.auth_url()


def test_youtube_pages(monkeypatch):
    from fastapi.testclient import TestClient
    from agent import auth, jobs, web
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg", "YOUTUBE_REFRESH_TOKEN": "rt", "YOUTUBE_CLIENT_ID": "cid"})
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))

    async def status(force=False):
        return {"ok": True, "problems": [], "can_reply": True,
                "channel": {"id": "UC1", "title": "Arambhika", "handle": "@arambhika-noida", "subscribers": "12",
                            "views": "345", "videos": "3"}}

    async def quota():
        return {"credits": 42.5, "details": {}}

    async def comments(channel_id, limit=30, force=False):
        return [{"id": "c1", "video_id": "yt1", "author": "Ravi", "text": "Rate for 18650 holder?", "published": "2026-12-14",
                 "replies": 0, "our_reply": ""}]
    posted = {}

    async def reply(cid, text):
        posted[cid] = text

    async def draft(comment):
        return "Thanks Ravi! Please WhatsApp us for rates."
    monkeypatch.setattr(youtube, "status", status)
    monkeypatch.setattr(youtube, "channel_comments", comments)
    monkeypatch.setattr(youtube, "reply", reply)
    monkeypatch.setattr(video, "quota", quota)
    monkeypatch.setattr(jobs, "comment_reply", draft)
    web._quota_cache.clear()
    with db.connect() as c:
        c.execute("INSERT INTO videos(day,title,script,description,tags,status,video_url,heygen_id,created_at,updated_at) "
                  "VALUES('2026-12-14','Nickel strip #Shorts','Hello there','Desc','[\"nickel\"]','ready',"
                  "'https://cdn/v.mp4','h1',?,?)", (db.iso(), db.iso()))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        page = client.get("/youtube").text
        assert "42.5" in page and "345" in page and "Approve &amp; post on YouTube" in page and "https://cdn/v.mp4" in page
        assert "Connect YouTube" not in page
        client.post("/videos/1/details", data={"title": "New title #Shorts", "description": "D2", "tags": "a, b"})
        assert video.get(1)["title"] == "New title #Shorts" and json.loads(video.get(1)["tags"]) == ["a", "b"]
        page = client.get("/youtube/comments").text
        assert "Rate for 18650 holder?" in page
        client.post("/youtube/draft", data={"cid": "c1", "comment": "Rate for 18650 holder?", "text": ""})
        assert "Please WhatsApp us" in client.get("/youtube/comments").text
        client.post("/youtube/reply", data={"cid": "c1", "text": "Thanks!"})
        assert posted == {"c1": "Thanks!"}
        assert client.get("/videos", follow_redirects=False).headers["location"] == "/youtube"
        assert db.get_setting("video_daily") is True
