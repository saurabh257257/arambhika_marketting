import asyncio
import json

import httpx

from agent import config, db, video, youtube


def test_video_flow(monkeypatch, claude):
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg"})
    db.set_setting("video_ad_style", False)   # plain HeyGen video here; ad version is tested in test_adstyle.py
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
        if request.url.path == "/v3/avatars/looks/av1":
            return httpx.Response(200, json={"data": {"id": "av1", "name": "R", "avatar_type": "studio_avatar",
                                                      "supported_api_engines": ["avatar_iii", "avatar_iv"]}})
        if request.url.path == "/v3/videos":
            body = json.loads(request.content)
            assert body["type"] == "avatar" and body["aspect_ratio"] == "9:16" and body["resolution"] == "1080p"
            assert body["script"] == "Hello" and body["avatar_id"] == "av1" and body["voice_id"] == "vo1"
            assert body["engine"] == {"type": "avatar_iii"} and body["caption"] == {"style": "default"}
            return httpx.Response(200, json={"data": {"video_id": "hv1", "status": "waiting"}})
        if request.url.path == "/v3/videos/hv1":
            return httpx.Response(200, json={"data": {"id": "hv1", "status": "completed", "duration": 38.2,
                                                      "video_url": "https://cdn.example/raw.mp4",
                                                      "captioned_video_url": "https://cdn.example/v.mp4"}})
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
    assert video.get(vid)["source"] == "custom" and video.get(vid)["hold"] == "yes"   # daily scripts get the product layout
    video.update(vid, source="")   # here: the plain HeyGen path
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


FAKE_AVATARS = [  # v3 /avatars/looks items
    {"id": "a_anna", "name": "Anna in Office", "gender": "female", "preview_image_url": "https://img/a.jpg",
     "preview_video_url": "https://vid/a.mp4", "avatar_type": "studio_avatar", "tags": [], "default_voice_id": "v_jenny",
     "supported_api_engines": ["avatar_iii", "avatar_iv"]},
    {"id": "a_rahul", "name": "Rahul Business Suit", "gender": "male", "preview_image_url": "https://img/r.jpg",
     "preview_video_url": "https://vid/r.mp4", "avatar_type": "studio_avatar", "tags": [], "default_voice_id": "v_prabhat",
     "supported_api_engines": ["avatar_iii", "avatar_iv"], "preferred_orientation": "portrait"},
    {"id": "a_tom", "name": "Tom Casual", "gender": "male", "preview_image_url": "https://img/t.jpg",
     "preview_video_url": "", "avatar_type": "studio_avatar", "tags": [], "default_voice_id": "",
     "supported_api_engines": ["avatar_v"]},
    {"id": "a_leo", "name": "Leo", "gender": "male", "preview_image_url": "https://img/l.jpg",
     "preview_video_url": "", "avatar_type": "studio_avatar", "tags": [], "default_voice_id": "v_kunal",
     "supported_api_engines": ["avatar_iv"]},
]
FAKE_VOICES = [  # v3 /models/audio/voices items
    {"voice_id": "v_jenny", "name": "Jenny", "language": "en", "gender": "female", "status": "ACTIVE", "preview_audio_url": "https://a/j.wav"},
    {"voice_id": "v_prabhat", "name": "Prabhat - Professional", "language": "en", "locale": "en-IN", "gender": "male", "status": "ACTIVE", "preview_audio_url": "https://a/p.mp3"},
    {"voice_id": "v_kunal", "name": "Kunal", "language": "en", "gender": "male", "status": "ACTIVE", "preview_audio_url": "https://a/k.mp3"},
    {"voice_id": "v_guy", "name": "Guy", "language": "en", "gender": "male", "status": "ACTIVE"},
    {"voice_id": "v_madhur", "name": "Madhur", "language": "hi", "gender": "male", "status": "ACTIVE", "preview_audio_url": "https://a/m.mp3"},
]


def heygen_lists(request: httpx.Request):
    """Fake v3 list endpoints, two pages of looks to test paging."""
    if request.url.path == "/v3/avatars/looks":
        if request.url.params.get("token") == "p2":
            return httpx.Response(200, json={"data": FAKE_AVATARS[2:], "has_more": False, "next_token": None})
        return httpx.Response(200, json={"data": FAKE_AVATARS[:2], "has_more": True, "next_token": "p2"})
    if request.url.path == "/v3/models/audio/voices":
        p = request.url.params
        if p.get("type") == "private":
            return httpx.Response(200, json={"data": [], "has_more": False, "next_token": None})
        return httpx.Response(200, json={"data": FAKE_VOICES, "has_more": False, "next_token": None})
    return None


def fake_heygen(monkeypatch):
    def handler(request: httpx.Request):
        r = heygen_lists(request)
        if r is not None:
            return r
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    video._choices_cache.clear()


def test_heygen_choices_put_indian_men_first(monkeypatch):
    config.set_values({"HEYGEN_API_KEY": "hg"})
    fake_heygen(monkeypatch)
    avatars, voices = asyncio.run(video.heygen_choices())
    assert [a["id"] for a in avatars if a["suggested"]] == ["a_rahul"]  # a_leo needs a costlier engine
    assert [a["id"] for a in avatars if not a["cheap"]] == ["a_leo", "a_tom"]
    assert avatars[0]["id"] == "a_rahul" and avatars[0]["voice_name"] == "Prabhat - Professional"
    assert {v["id"] for v in voices if v["suggested"]} == {"v_prabhat", "v_kunal", "v_madhur"}
    assert voices[0]["id"] == "v_prabhat"  # Indian English first
    assert [a["id"] for a in avatars if a["premium"]] == ["a_tom"]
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
        r = heygen_lists(request)
        if r is not None:
            return r
        if request.url.path == "/v3/videos":
            body = json.loads(request.content)
            sizes.append(body["resolution"])
            assert body["avatar_id"] == "a_rahul" and body["voice_id"] == "v_prabhat"
            if body["resolution"] == "1080p":
                return httpx.Response(400, json={"error": {"code": "x", "message": "Resolution not allowed on your plan"}})
            return httpx.Response(200, json={"data": {"video_id": "hv9", "status": "waiting"}})
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    video._choices_cache.clear()
    asyncio.run(video.render(1))
    assert sizes == ["1080p", "720p"]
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
        return {"credits": 42.5, "label": "42.5 credits left"}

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
    web._fast_cache.clear()
    with db.connect() as c:
        c.execute("INSERT INTO videos(day,title,script,description,tags,status,video_url,heygen_id,created_at,updated_at) "
                  "VALUES('2026-12-14','Nickel strip #Shorts','Hello there','Desc','[\"nickel\"]','ready',"
                  "'https://cdn/v.mp4','h1',?,?)", (db.iso(), db.iso()))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        page = client.get("/videos/library").text
        assert "Post on YouTube now" in page and "/videos/1/file.mp4" in page and "Nickel strip" not in page.split("vgrid")[0]
        assert client.get("/videos/1/file.mp4", follow_redirects=False).headers["location"] == "https://cdn/v.mp4"
        page = client.get("/videos/schedule").text
        assert "42.5" in page and "12 subscribers" in page and "Hello there" not in page
        assert "Connect YouTube" not in page and '<option value="1"' in page
        client.post("/videos/1/details", data={"title": "New title #Shorts", "description": "D2", "tags": "a, b"})
        assert video.get(1)["title"] == "New title #Shorts" and json.loads(video.get(1)["tags"]) == ["Shorts", "a", "b"]
        page = client.get("/youtube/comments").text
        assert "Rate for 18650 holder?" in page
        client.post("/youtube/draft", data={"cid": "c1", "comment": "Rate for 18650 holder?", "text": ""})
        assert "Please WhatsApp us" in client.get("/youtube/comments").text
        client.post("/youtube/reply", data={"cid": "c1", "text": "Thanks!"})
        assert posted == {"c1": "Thanks!"}
        assert client.get("/videos", follow_redirects=False).headers["location"] == "/videos/create"
        assert client.get("/youtube", follow_redirects=False).headers["location"] == "/videos/library"
        assert db.get_setting("video_daily") is True


def test_heygen_quota_v3(monkeypatch):
    config.set_values({"HEYGEN_API_KEY": "hg"})

    def handler(request: httpx.Request):
        assert request.url.path == "/v3/users/me"
        return httpx.Response(200, json={"data": {"billing_type": "wallet",
                                                  "wallet": {"currency": "usd", "remaining_balance": 125.5}}})
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    q = asyncio.run(video.quota())
    assert q == {"credits": 125.5, "label": "$125.50 left"}


def test_same_alert_not_repeated():
    from agent import db as d
    for _ in range(5):
        d.notify("alert", "Fixed WhatsApp delivery", "/activity")
    with d.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM notifications WHERE seen=0").fetchone()[0] == 1
        c.execute("INSERT INTO notifications(ts,level,text) VALUES('x','alert','Fixed WhatsApp delivery')")
    assert d.collapse_duplicate_alerts() == 1


def test_30_second_limit(monkeypatch, claude):
    video.init()
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,min_rate,status,description,updated_at) "
                  "VALUES('p1','Nickel Strip','Nickel','nickel-strip',120,'active','Pure nickel',?)", (db.iso(),))
    long = " ".join(["word"] * 90) + ". WhatsApp us today."
    short = " ".join(["word"] * 55) + ". WhatsApp us today."
    base = {"product_id": "p1", "title": "T #Shorts", "description": "D", "tags": ["a"]}
    claude([("video_script", dict(base, script=long))], [("video_script", dict(base, script=short))])
    vid = asyncio.run(video.make_script("p1"))
    assert video.word_count(video.get(vid)["script"]) <= video.MAX_WORDS
    assert video.get(vid)["script"] == short
    # a long script approved by hand is shortened and waits for approval again, not sent to HeyGen
    claude([("video_script", dict(base, script=short))])
    video.update(vid, script=long, status="failed")
    asyncio.run(video.render(vid))
    v = video.get(vid)
    assert v["status"] == "script_ready" and "under 30 seconds" in v["error"] and not v["heygen_id"]
    assert v["script"] == short
    s = video.shorten(long + " Second. Third sentence here.")
    assert video.word_count(s) <= video.MAX_WORDS and s.endswith("Third sentence here.")


def test_failed_video_retries_with_valid_idempotency_key(monkeypatch):
    import re
    from fastapi.testclient import TestClient
    from agent import auth, web
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg"})
    db.set_setting("heygen_avatar_id", "a_rahul")
    db.set_setting("heygen_voice_id", "v_prabhat")
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    title = "21700 H Type Nickel Strip 31mm x 0.15mm | 2P with Holder | Arambhika #Shorts"
    product = "Nickel Strip Plated 2P(21700) 31x0.15 mm CD 22.5 with holder with slit"
    with db.connect() as c:
        c.execute("INSERT INTO videos(day,product_name,title,script,description,tags,status,error,created_at,updated_at) "
                  "VALUES('2026-12-14',?,?,?,?,'[]','failed',?,?,?)",
                  (product, title, "Short script for the holder strip.", "Desc",
                   "HeyGen: Invalid Idempotency-Key header", db.iso(), "2026-12-14T15:30:00+00:00"))
    keys = []

    def handler(request: httpx.Request):
        if request.url.path == "/v3/avatars/looks/a_rahul":
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}})
        if request.url.path == "/v3/videos":
            keys.append(request.headers["Idempotency-Key"])
            assert json.loads(request.content)["title"] == title
            return httpx.Response(200, json={"data": {"video_id": "hv5", "status": "waiting"}})
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    assert re.fullmatch(r"[A-Za-z0-9_\-:.]{1,255}", video.idempotency_key(1, "1080p", "2026-12-14T15:30:00+00:00"))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        client.post("/videos/1/script", data={"title": title, "script": "Short script for the holder strip.",
                                               "description": "Desc", "tags": "", "action": "render"})
    assert keys and all(re.fullmatch(r"[A-Za-z0-9_\-:.]{1,255}", k) for k in keys)
    v = video.get(1)
    assert v["status"] == "rendering" and v["heygen_id"] == "hv5" and v["error"] == ""


def test_avatar6_only_presenter_is_stopped_before_spending(monkeypatch):
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg"})
    db.set_setting("heygen_avatar_id", "a6")
    db.set_setting("heygen_voice_id", "v1")
    with db.connect() as c:
        c.execute("INSERT INTO videos(day,title,script,status,created_at,updated_at) VALUES('d','Busbar','Short one.','failed',?,?)",
                  (db.iso(), db.iso()))
    db.set_setting("heygen_engine", "avatar_iii")
    sent = []

    def handler(request: httpx.Request):
        if request.url.path == "/v3/avatars/looks/a6":
            return httpx.Response(200, json={"data": {"id": "a6", "name": "Six", "avatar_type": "studio_avatar",
                                                      "supported_api_engines": ["heygen-avatar-6", "heygen-avatar-6-turbo"]}})
        if request.url.path == "/v3/videos":
            sent.append(json.loads(request.content)["engine"])
            return httpx.Response(200, json={"data": {"video_id": "h6", "status": "waiting"}})
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    video._choices_cache.clear()
    asyncio.run(video.render(1))
    v = video.get(1)
    assert sent == [] and v["status"] == "script_ready" and "Avatar 6 Turbo" in v["error"]
    db.set_setting("heygen_engine", "auto")
    asyncio.run(video.render(1))
    assert sent == [{"type": "heygen-avatar-6-turbo"}] and video.get(1)["status"] == "rendering"


def test_picker_shows_only_cheap_indian_presenters_and_hinglish_voices(monkeypatch):
    from fastapi.testclient import TestClient
    from agent import auth, web
    config.set_values({"HEYGEN_API_KEY": "hg"})
    fake_heygen(monkeypatch)
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    avatars, voices = asyncio.run(video.heygen_choices())
    many = avatars + [dict(avatars[0], id=f"r{i}", name=f"Rahul {i}", group=f"g{i}") for i in range(15)]
    a, v = video.shortlist(many, voices)
    assert len(a) == 10 and all(x["cheap"] for x in a)
    a, _ = video.shortlist(avatars, voices)
    assert [x["id"] for x in a] == ["a_rahul", "a_leo"]  # Tom is not Indian: never used to fill the list
    assert {x["id"] for x in v} == {"v_prabhat", "v_kunal", "v_madhur"}
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        page = client.get("/videos/setup").text
        assert "Rahul Business Suit" in page and "Anna in Office" not in page
        assert page.index("Rahul Business Suit") < page.index("Leo")  # cheapest first
        assert "Tom Casual" not in page and "make our own Indian presenter" in page
        assert "How to record the voice" in page and "Only add the voice" in page
        assert "Madhur" in page and "Jenny" not in page and "Guy" not in page


def _jpeg() -> bytes:
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (60, 90), (120, 90, 70)).save(buf, "JPEG")
    return buf.getvalue()


def test_presenter_photos_checked_by_claude_decide_the_picker(monkeypatch):
    from types import SimpleNamespace
    from agent import faces
    looks = []
    for i, (name, group) in enumerate([("Anton Office 1", "g_anton"), ("Anton Office 2", "g_anton"),
                                       ("Nikhil Front", "g_nikhil"), ("Kabir Desk 1", "g_kabir"),
                                       ("Kabir Desk 2", "g_kabir"), ("Kabir Desk 3", "g_kabir"),
                                       ("Priya", "g_priya")]):
        looks.append({"id": f"l{i}", "name": name, "group": group, "gender": "female" if name == "Priya" else "male",
                      "image": f"https://img/{i}.jpg", "tags": [], "voice_name": "", "fit": 2, "cost_rank": 0,
                      "cheap": True, "cost": "about $0.50"})
    # Before any photo is checked, Indian names count and are marked as a guess; Anton is never a filler.
    a, _ = video.shortlist(looks, [])
    assert [x["name"] for x in a] == ["Kabir Desk 1", "Kabir Desk 2", "Nikhil Front"] and all(x["guess"] for x in a)

    fetched = []

    def handler(request: httpx.Request):
        fetched.append(str(request.url))
        return httpx.Response(200, content=_jpeg(), headers={"content-type": "image/jpeg"})
    real = httpx.AsyncClient
    monkeypatch.setattr(faces.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    asked = []

    async def ask(params):
        content = params["messages"][0]["content"]
        asked.append(sum(1 for c in content if c["type"] == "image"))
        # photo order: Anton, Nikhil, Kabir (one per person, women skipped)
        items = [{"photo": 1, "indian": False}, {"photo": 2, "indian": True}, {"photo": 3, "indian": True}]
        return SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"items": items})],
                               usage=SimpleNamespace(input_tokens=500, output_tokens=40))
    monkeypatch.setattr(faces, "_ask", ask)
    assert len(faces.pending(looks)) == 3
    assert asyncio.run(faces.check(looks)) == 3
    assert asked == [3] and len(fetched) == 3 and faces.pending(looks) == []
    a, _ = video.shortlist(looks, [])
    assert [x["name"] for x in a] == ["Kabir Desk 1", "Kabir Desk 2", "Nikhil Front"]  # two looks per person at most
    assert not any(x["guess"] for x in a)
    # Claude's answer beats the name: an "Anton" who looks Indian is shown, a "Nikhil" who doesn't is not.
    faces.mark(looks[0], True)
    faces.mark(looks[2], False)
    assert [x["name"] for x in video.shortlist(looks, [])[0]] == ["Anton Office 1", "Anton Office 2", "Kabir Desk 1",
                                                                  "Kabir Desk 2"]
    with db.connect() as c:
        assert c.execute("SELECT task FROM usage").fetchone()["task"] == "presenter_check"


def test_make_our_own_indian_presenter(monkeypatch):
    from agent import faces
    config.set_values({"HEYGEN_API_KEY": "hg"})
    monkeypatch.setattr(video, "NEW_PRESENTER_POLL", 0)
    sent, polls = [], []

    def handler(request: httpx.Request):
        if request.url.path == "/v3/avatars" and request.method == "POST":
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"data": {"avatar_item": {"id": "own1", "name": "Arambhika presenter",
                                                                      "group_id": "g_own", "status": "processing"}}})
        if request.url.path == "/v3/avatars/looks/own1":
            polls.append(1)
            return httpx.Response(200, json={"data": {"id": "own1", "name": "Arambhika presenter", "group_id": "g_own",
                                                      "status": "completed", "supported_api_engines": ["avatar_iii", "avatar_iv"]}})
        r = heygen_lists(request)
        if r is not None:
            return r
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    new = asyncio.run(video.make_presenter())
    assert new["id"] == "own1" and db.get_setting("heygen_avatar_id") == "own1" and polls == [1]
    assert sent[0]["type"] == "prompt" and "Indian man" in sent[0]["prompt"] and "avatar_id" not in sent[0]
    assert faces.verdict({"id": "own1", "group": "g_own"}) is True
    asyncio.run(video.make_presenter(photo=_jpeg()))
    assert sent[1]["type"] == "photo" and sent[1]["file"]["type"] == "base64"


def test_new_presenter_photo_needs_consent(monkeypatch):
    from fastapi.testclient import TestClient
    from agent import auth, web
    config.set_values({"HEYGEN_API_KEY": "hg"})
    fake_heygen(monkeypatch)
    started = []
    monkeypatch.setattr(web, "_refresh", lambda key, make: started.append(key))
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        r = client.post("/videos/presenter/new", files={"photo": ("me.jpg", _jpeg(), "image/jpeg")})
        assert "agreed" in r.text and "new_presenter" not in started
        client.post("/videos/presenter/new", data={"description": "Indian man"})
        assert "new_presenter" in started


def test_presenter_waiting_for_consent_stops_with_a_clear_message(monkeypatch):
    config.set_values({"HEYGEN_API_KEY": "hg"})
    monkeypatch.setattr(video, "NEW_PRESENTER_POLL", 0)

    def handler(request: httpx.Request):
        if request.url.path == "/v3/avatars":
            return httpx.Response(200, json={"data": {"avatar_item": {"id": "own2", "status": "pending_consent"}}})
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    db.set_setting("heygen_avatar_id", "old")
    try:
        asyncio.run(video.make_presenter(photo=_jpeg()))
        raise AssertionError("should stop")
    except RuntimeError as e:
        assert "consent" in str(e)
    assert db.get_setting("heygen_avatar_id") == "old"


def _m4a(seconds: int = 8) -> bytes:
    import subprocess
    from agent import adstyle
    return subprocess.run([adstyle.ffmpeg_exe(), "-loglevel", "error", "-f", "lavfi", "-i",
                           f"sine=frequency=220:duration={seconds}", "-c:a", "aac", "-f", "ipod", "-y", "/tmp/_t.m4a"],
                          capture_output=True, check=True) and open("/tmp/_t.m4a", "rb").read()


def test_make_our_own_voice_from_a_phone_recording(monkeypatch):
    config.set_values({"HEYGEN_API_KEY": "hg"})
    monkeypatch.setattr(video, "NEW_PRESENTER_POLL", 0)
    sent, polls = [], []

    def handler(request: httpx.Request):
        if request.url.path == "/v3/models/audio/voices" and request.method == "POST":
            sent.append(json.loads(request.content))
            return httpx.Response(202, json={"data": {"voice_id": "v_own", "status": "PENDING"}})
        if request.url.path == "/v3/models/audio/voices/v_own":
            polls.append(1)
            return httpx.Response(200, json={"data": {"voice_id": "v_own", "name": "Arambhika voice", "status": "ACTIVE"}})
        raise AssertionError(request.url)
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    got = asyncio.run(video.make_voice(_m4a()))
    assert got["id"] == "v_own" and db.get_setting("heygen_voice_id") == "v_own" and polls == [1]
    body = sent[0]
    assert body["mode"] == "instant" and len(body["audio"]) == 1 and body["audio"][0]["media_type"] == "audio/wav"
    import base64
    assert base64.b64decode(body["audio"][0]["data"])[:4] == b"RIFF"
    try:
        asyncio.run(video.make_voice(_m4a(2)))
        raise AssertionError("too short")
    except RuntimeError as e:
        assert "5 seconds" in str(e)


def test_own_voices_show_first_in_the_picker():
    voices = [{"id": "p1", "name": "Rahul", "language": "hi", "gender": "male", "fit": 9, "tags": []},
              {"id": "v_own", "name": "Arambhika voice", "language": "", "gender": "", "fit": 0, "tags": [], "own": True}]
    _, vo = video.shortlist([], voices)
    assert [v["id"] for v in vo] == ["v_own", "p1"]


def test_voice_upload_needs_consent_and_can_go_alone(monkeypatch):
    from fastapi.testclient import TestClient
    from agent import auth, web
    config.set_values({"HEYGEN_API_KEY": "hg"})
    fake_heygen(monkeypatch)
    started, calls = [], []
    monkeypatch.setattr(web, "_refresh", lambda key, make: started.append(key))
    monkeypatch.setattr(video, "make_presenter", lambda *a, **kw: calls.append((a, kw)))
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        r = client.post("/videos/presenter/new", data={"only_voice": "1"},
                        files={"voice": ("me.m4a", b"abc", "audio/mp4")})
        assert "agreed" in r.text and "new_presenter" not in started
        r = client.post("/videos/presenter/new", data={"only_voice": "1", "agree": "1"},
                        files={"voice": ("me.m4a", b"abc", "audio/mp4")})
        assert "new_presenter" in started and "our own voice" in r.text
