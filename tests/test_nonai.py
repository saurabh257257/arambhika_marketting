import asyncio
import io
import json
import subprocess

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from agent import auth, db, instagram, nonai, slideshow, studio, video, youtube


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
    assert len(slideshow.detail_card(["Nickel Strip", "8 mm", ""])) == 2  # headline + big spec label
    assert slideshow.detail_card(["", "", ""]) == []
    assert slideshow.still(job, 6.0).getpixel((540, 900)) == (255, 255, 255)   # flash into the end card
    push = slideshow.still(job, 3.0)                                    # 1 -> 2 slides in from the right
    assert push.tobytes() != slideshow.still(job, 2.7).tobytes()
    assert slideshow.still(job, 0.0).getpixel((1060, 1500)) != (255, 255, 255)  # the first frame is not blank


def test_instagram_cover_moment_has_picture_and_all_text(tmp_path):
    pic = tmp_path / "a.jpg"
    pic.write_bytes(_jpg())
    slide = {"path": str(pic), "lines": ["Nickel Strip", "8 mm", "Pure nickel"], "price": "₹99 / pc", "premium": True}
    slides = slideshow.build({"slides": [slide, slide], "per": slideshow.MIN_PER})   # the shortest slide there is
    at = instagram.COVER_MS / 1000
    assert all(p.start + p.dur <= at for p in slides[0].pieces)
    assert at < slides[0].length - slideshow.TRANSITION / 2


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
        assert "Bright business" in page and "/videos/music/1-bright-business" in page and "Language and voice" in page
        assert "Desi dhol" in page and 'value="hi"' in page and "free Indian voices" in page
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


def _wav(path, seconds):
    import wave
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\x00\x10" * int(24000 * seconds))
    return seconds


def test_fit_lengths_makes_room_for_the_voice_and_stays_under_30():
    lengths, end, tempo = slideshow.fit_lengths(3, [2.0, None, 1.0])
    assert lengths == [3, 3, 3] and end == slideshow.END_SECONDS and tempo == 1.0
    lengths, end, tempo = slideshow.fit_lengths(3, [4.5, 2.0], 2.5)
    assert lengths[0] > 4.5 and end > 2.5 and tempo == 1.0
    lengths, end, tempo = slideshow.fit_lengths(3, [4.0] * 9, 3.0)        # too much talk: faster voice, still <= 30
    assert tempo > 1.0 and sum(lengths) + end <= 30
    lengths, end, tempo = slideshow.fit_lengths(3, [9.0] * 9, 6.0)
    assert tempo == slideshow.MAX_TEMPO and sum(lengths) + end <= 30 and min(lengths) >= slideshow.MIN_PER


def test_indian_scripts_mix_with_english_words():
    from PIL import features
    from agent import lang
    assert features.check("raqm")      # joins Indian letters correctly (comes with the Pillow wheel)
    f = slideshow.Face(slideshow.FONT_BOLD, 60, "ta")
    runs = f.runs("நிக்கல் Nickel Strip 8 mm")
    assert len(runs) == 2 and runs[0][1] is f.indic and runs[1][1] is f.latin
    assert slideshow.Face(slideshow.FONT_BOLD, 60, "hi").runs("निकल स्ट्रिप 8 mm")[0][1] is not None
    assert len(slideshow.Face(slideshow.FONT_BOLD, 60, "hi").runs("निकल 8 mm")) == 1     # Poppins has Hindi letters
    for code in lang.LANGS:
        assert code in lang.CTA and code in lang.CTA_SUB
        font = lang.script_font(code)
        assert font is None or font.exists()
        assert slideshow.end_card("93155 45821", "www.arambhika.com", code)[1]


def test_hindi_video_with_voice_over(monkeypatch, tmp_path):
    from agent import lang, tts
    _setup()
    async def picture(pid, pic=0):
        return _jpg((90, 90, 90))
    monkeypatch.setattr(nonai, "_product_picture", picture)
    asked = {}

    async def script(slides, seconds, code):
        asked.update(code=code, n=len(slides))
        return {"slides": [{"lines": ["निकल स्ट्रिप", "8 mm", "बैटरी पैक के लिए"], "say": "यह निकल स्ट्रिप बैटरी पैक के लिए बेस्ट है"},
                           {"lines": ["होल्डर", "18650", ""], "say": ""}],
                "cta": "आज ही WhatsApp करें", "title": "बैटरी पार्ट्स हिंदी में", "by": "claude"}
    spoken = []

    async def speak(text, code, out):
        spoken.append((text, code))
        return _wav(out, 4.5 if "बेस्ट" in text else 2.5)
    monkeypatch.setattr(lang, "script", script)
    monkeypatch.setattr(tts, "speak", speak)
    monkeypatch.setattr(tts, "ready", lambda: True)
    plan = [{"kind": "product", "id": "p1", "lines": ["Nickel Strip", "8 mm", "For packs"]},
            {"kind": "product", "id": "p1", "lines": ["Holder", "18650", ""]}]
    vid = nonai.create("Battery parts", "", "", plan, [], "6-desi-dhol", 3, language="hi", voice=True)
    asyncio.run(nonai.make(vid))
    v = video.get(vid)
    assert v["status"] == "ready", v["error"]
    assert asked == {"code": "hi", "n": 2} and [c for _, c in spoken] == ["hi", "hi"]
    info = _probe(video.ad_path(vid))
    # picture 1 grows to fit its 4.5 s sentence, picture 2 keeps 3 s, end card fits the closing line
    assert info["audio"] and 10.0 < info["duration"] <= 30
    assert v["title"].startswith("बैटरी पार्ट्स हिंदी में") and "Hindi" in json.loads(v["tags"])
    assert v["lang"] == "hi" and not v["error"]


def test_language_video_without_voice_key_or_claude_still_made(monkeypatch):
    from agent import lang, tts
    _setup()
    async def picture(pid, pic=0):
        return _jpg((90, 90, 90))
    monkeypatch.setattr(nonai, "_product_picture", picture)

    async def no_claude(slides, seconds, code):
        raise RuntimeError("budget used up")
    monkeypatch.setattr(lang, "script", no_claude)

    async def no_voice(text, code, out):
        raise RuntimeError("no voice service answered")
    monkeypatch.setattr(tts, "speak", no_voice)
    plan = [{"kind": "product", "id": "p1", "lines": ["Nickel Strip", "8 mm", ""]}]
    vid = nonai.create("", "", "", plan, [], "", 3, language="ta", voice=True)
    asyncio.run(nonai.make(vid))
    v = video.get(vid)
    assert v["status"] == "ready" and "Made in English" in v["error"] and "Made without voice" in v["error"]


def test_free_voices_edge_first_then_gtts_and_google_only_with_key(monkeypatch, tmp_path):
    from agent import config, tts
    _setup()
    calls = []

    def fake(name, ok):
        async def fn(text, code, out):
            calls.append(name)
            if not ok:
                raise RuntimeError(name + " down")
            _wav(out, 1.5)
        return fn
    monkeypatch.setattr(tts, "_google", fake("google", True))
    monkeypatch.setattr(tts, "_edge", fake("edge", False))
    monkeypatch.setattr(tts, "_gtts", fake("gtts", True))
    monkeypatch.setattr(tts, "google_ready", lambda: False)
    assert asyncio.run(tts.speak("नमस्ते", "hi", tmp_path / "a.wav")) == 1.5
    assert calls == ["edge", "gtts"] and tts.used_this_month() == 6
    calls.clear()
    monkeypatch.setattr(tts, "google_ready", lambda: True)
    asyncio.run(tts.speak("hello", "en", tmp_path / "b.wav"))
    assert calls == ["google"]
    monkeypatch.setattr(tts, "_gtts", fake("gtts", False))
    monkeypatch.setattr(tts, "google_ready", lambda: False)
    try:
        asyncio.run(tts.speak("x", "pa", tmp_path / "c.wav"))
        raise AssertionError("should fail")
    except RuntimeError as e:
        assert "edge down" in str(e) and "gtts down" in str(e)
    assert tts.EDGE_VOICES["hi"] and not tts.EDGE_VOICES["pa"]
