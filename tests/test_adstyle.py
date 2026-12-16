import asyncio
import io
import json
import subprocess

import httpx
import pytest
from PIL import Image, ImageDraw

from agent import adstyle, config, db, video, youtube

SCRIPT = ("Battery pack bana rahe ho? Arambhika ka BMS board dekho. Yeh board sirf 22.5 mm wide hai. "
          "Price sirf 450 rupees. E-bike packs ke liye best. WhatsApp karo.")


def test_prices_never_shown():
    assert adstyle.has_price("Price sirf 450 rupees.")
    assert adstyle.has_price("Rs 450 per piece") and adstyle.has_price("₹99") and adstyle.has_price("Best rates in Noida")
    assert not adstyle.has_price("Discharge rate 10C, 22.5 mm wide")
    out = adstyle.strip_prices(SCRIPT)
    assert "450" not in out and "22.5 mm wide" in out and out.endswith("WhatsApp karo.")
    data = video.no_prices({"script": SCRIPT, "title": "BMS #Shorts", "description": "Rate is Rs 450.\nLink",
                            "tags": ["bms", "bms price"]})
    assert "450" not in data["script"] and data["description"] == "Link" and data["tags"] == ["bms"]
    facts = adstyle.clean_facts([{"label": "Price", "value": "Rs 450", "say": "", "measure": "none"},
                                 {"label": "Width", "value": "22.5 mm", "say": "22.5 mm wide", "measure": "horizontal"},
                                 {"label": "Length", "value": "60 mm", "say": "", "measure": "vertical"},
                                 {"label": "Use", "value": "E-bike packs", "say": "E-bike packs", "measure": "none"},
                                 {"label": "Cells", "value": "4S", "say": "", "measure": "none"},
                                 {"label": "Extra", "value": "x", "say": "", "measure": "none"}])
    assert [f.label for f in facts] == ["Width", "Length", "Use", "Cells"]   # no price, at most 4
    assert [f.measure for f in facts] == ["horizontal", "none", "none", "none"]   # one size marker only


def test_facts_appear_when_spoken():
    srt = ("1\n00:00:00,000 --> 00:00:04,000\nBattery pack bana rahe ho? Arambhika ka BMS board dekho.\n\n"
           "2\n00:00:04,000 --> 00:00:08,000\nYeh board sirf 22.5 mm wide hai.\n\n"
           "3\n00:00:08,000 --> 00:00:12,000\nE-bike packs ke liye best. WhatsApp karo.\n")
    cues = adstyle.parse_srt(srt)
    assert len(cues) == 3 and cues[1][0] == 4.0
    words = adstyle.word_times(cues, "", 12)
    facts = adstyle.clean_facts([{"label": "Use", "value": "E-bike packs", "say": "E-bike packs", "measure": "none"},
                                 {"label": "Width", "value": "22.5 mm", "say": "22.5 mm wide", "measure": "none"},
                                 {"label": "Type", "value": "BMS", "say": "not in script", "measure": "none"}])
    facts = adstyle.schedule(facts, words, 12)
    at = {f.label: f.at for f in facts}
    assert 5 <= at["Width"] <= 6 and 7.9 <= at["Use"] <= 8.1
    assert all(1.0 <= f.at <= 8.0 for f in facts)
    times = sorted(f.at for f in facts)
    assert all(b - a >= 1.49 for a, b in zip(times, times[1:]))
    caps = adstyle.caption_chunks(cues, "", 12)
    assert caps[0][0] == 0 and caps[-1][1] == 12 and all(len(c[2].split()) <= 6 for c in caps)


def _ffmpeg():
    try:
        return adstyle.ffmpeg_exe()
    except RuntimeError:
        pytest.skip("no ffmpeg")


def _photo() -> bytes:
    im = Image.new("RGB", (900, 700), "white")
    ImageDraw.Draw(im).rectangle((150, 250, 750, 450), fill=(60, 110, 80))
    buf = io.BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def test_ad_version_made_and_posted(monkeypatch, claude, tmp_path):
    ff = _ffmpeg()
    raw = tmp_path / "heygen.mp4"
    subprocess.run([ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0xE6EAEF:s=360x640:r=25:d=4",
                    "-f", "lavfi", "-i", "sine=f=220:d=4", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-shortest", str(raw)], check=True)
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg"})
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,min_rate,status,description,updated_at,image_doc_id,image_name) "
                  "VALUES('p1','BMS 4S 40A','BMS','bms-4s',450,'active','Protection board, 22.5 mm wide',?,'doc1','bms.jpg')",
                  (db.iso(),))
        cur = c.execute("INSERT INTO videos(day,product_id,product_name,title,script,status,heygen_id,video_url,created_at,"
                        "updated_at) VALUES('2026-12-15','p1','BMS 4S 40A','BMS board #Shorts',?, 'rendering','hv1','',?,?)",
                        (SCRIPT, db.iso(), db.iso()))
        vid = cur.lastrowid
    srt = "1\n00:00:00,000 --> 00:00:02,000\nYeh board sirf 22.5 mm wide hai.\n\n2\n00:00:02,000 --> 00:00:04,000\nWhatsApp karo.\n"

    def handler(request: httpx.Request):
        if request.url.path == "/v3/videos/hv1":
            return httpx.Response(200, json={"data": {"id": "hv1", "status": "completed", "duration": 4,
                                                      "video_url": "https://cdn.example/raw.mp4",
                                                      "captioned_video_url": "https://cdn.example/cap.mp4",
                                                      "subtitle_url": "https://cdn.example/sub.srt"}})
        if request.url.path == "/raw.mp4":
            return httpx.Response(200, content=raw.read_bytes())
        if request.url.path == "/sub.srt":
            return httpx.Response(200, text=srt)
        if request.url.path.startswith("/zimg/doc1"):
            return httpx.Response(200, content=_photo(), headers={"content-type": "image/jpeg"})
        raise AssertionError(request.url)

    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    fake = claude([("ad_facts", {"facts": [
        {"label": "Width", "value": "22.5 mm", "say": "22.5 mm wide", "measure": "horizontal"},
        {"label": "Price", "value": "Rs 450", "say": "", "measure": "none"},
        {"label": "Use", "value": "E-bike packs", "say": "WhatsApp karo", "measure": "none"}]})])
    uploaded = {}

    async def fake_upload(path, title, description, tags, privacy):
        uploaded.update(name=path.name, size=path.stat().st_size)
        return "yt9"
    monkeypatch.setattr(youtube, "upload", fake_upload)

    async def flow():
        await video.poll_rendering()
        assert video.get(vid)["ad_status"] == "making"
        await asyncio.gather(*video._ad_tasks)
    asyncio.run(flow())
    v = video.get(vid)
    assert v["status"] == "ready" and v["ad_status"] == "done", v["ad_error"]
    assert [f["label"] for f in json.loads(v["ad_facts"])] == ["Width", "Use"]
    assert video.ad_path(vid).stat().st_size > 10000
    # Claude saw the photo and the product data without its price
    msg = fake.requests[0]["messages"][0]["content"]
    assert msg[0]["type"] == "image" and "450" not in json.dumps(msg[1])
    with db.connect() as c:
        assert c.execute("SELECT 1 FROM notifications WHERE level='approval'").fetchone()
    asyncio.run(video.publish(vid))
    assert uploaded["name"] == f"ad-{vid}.mp4" and video.get(vid)["status"] == "published"
    assert video.ad_path(vid).exists()   # stays in the Library


def test_ad_failure_keeps_plain_video(monkeypatch):
    video.init()
    config.set_values({"HEYGEN_API_KEY": "hg"})
    with db.connect() as c:
        vid = c.execute("INSERT INTO videos(day,title,script,status,heygen_id,video_url,created_at,updated_at) "
                        "VALUES('d','T','Hello','ready','hv2','https://cdn/v.mp4',?,?)", (db.iso(), db.iso())).lastrowid

    def handler(request):
        return httpx.Response(500, json={"error": {"message": "down"}})
    real = httpx.AsyncClient
    monkeypatch.setattr(video.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))
    asyncio.run(video.make_ad(vid))
    v = video.get(vid)
    assert v["ad_status"] == "failed" and v["status"] == "ready" and v["video_url"]
    with db.connect() as c:
        assert c.execute("SELECT 1 FROM notifications WHERE level='alert' AND text LIKE '%plain video is kept%'").fetchone()
