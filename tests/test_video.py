import asyncio
import json
from types import SimpleNamespace

import httpx

from agent import config, db, video, youtube


def test_video_flow(monkeypatch):
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg"})
    db.set_setting("heygen_avatar_id", "av1")
    db.set_setting("heygen_voice_id", "vo1")
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,min_rate,status,description,updated_at) "
                  "VALUES('p1','Nickel Strip 0.15mm','Nickel','nickel-strip',120,'active','Pure nickel',?)", (db.iso(),))

    script = {"title": "Pure nickel strip #Shorts", "script": "Hello", "description": "Link", "tags": ["nickel"]}

    class FakeMessages:
        async def create(self, **kw):
            return SimpleNamespace(stop_reason="end_turn",
                                   content=[SimpleNamespace(type="text", text=json.dumps(script))])

    class FakeAnthropic:
        def __init__(self, **kw):
            self.messages = FakeMessages()
            self.beta = SimpleNamespace(messages=FakeMessages())
    monkeypatch.setattr(video.anthropic, "AsyncAnthropic", FakeAnthropic)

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
    asyncio.run(video.render(vid))
    assert video.get(vid)["status"] == "rendering"
    asyncio.run(video.poll_rendering())
    assert video.get(vid)["status"] == "ready"
    asyncio.run(video.publish(vid))
    v = video.get(vid)
    assert v["status"] == "published" and v["youtube_id"] == "yt123"
    assert uploaded == {"title": "Pure nickel strip #Shorts", "size": 7, "privacy": "public"}
