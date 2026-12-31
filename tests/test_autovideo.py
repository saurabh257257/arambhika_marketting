import asyncio
import json
import random
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from agent import auth, autovideo, config, db, nonai, studio, video

CATS = [("Cell Holder General Use", "CELL HOLDER 18650 (1X2)", "GCH1"), ("Cell Holder General Use", "CELL HOLDER 21700 (6X8)", "GCH2"),
        ("Nickel Strip Plated", "Nickel Strip Plated 2P(18650) 26x0.15 mm CD 19", "PN1"),
        ("Nickel Strip Pure", "Nickel Strip Pure 1P 8x0.20 mm", "PN2"),
        ("Insulation Paper General Use", "Insulation Paper 18650", "GIP1"),
        ("Silicone Wire General Use", "Silicone Wire 7AWG Red", "GSW1"),
        ("Tapes Premium", "Kapton Tape - 25mmX33mtr (Premium)", "PKT1"), ("Tapes Premium", "Filament Tape - 48mmX50mtr (Premium)", "PFT2"),
        ("PVC General Use", "PVC Sleeve 320mm Roll", "GPVC"), ("Epoxy Premium", "EPOXY SHEET (502*338*2MM) (Premium)", "PE4"),
        ("Copper Bus Bar", "Copper BUS BAR Universal (60x20x2mm) - Tin", "PCP2"), ("HST General Use", "Heat Shrink Tube 16mm Black", "GHS")]
NICKEL_DESC = ("Nickel Strip Plated 2P(18650) 26x0.15 mm CD 19 Type: H-type strip (2P) Cell format: 18650 Width: 26 mm "
               "Thickness: 0.15 mm Cell distance (CD): 19 mm Holder: Without holder Plating: Nickel plated, 2 microns "
               "Unit: Sold per KG Nickel Strip (SKU PN1) from Arambhika. Rs 760 per KG. Minimum order 3 KG.\n"
               "Q: What is it used for?\nA: Spot welding.")


def _setup(n_copies: int = 1):
    studio.init()
    autovideo.init()
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    db.set_setting("auto_clean_21dec", True)     # the one-time clean has its own test
    db.set_setting("auto_cellfmt_fix", True)
    db.set_setting("auto_variety_31dec", True)
    with db.connect() as c:
        for k in range(n_copies):
            for i, (cat, name, sku) in enumerate(CATS):
                desc = NICKEL_DESC if sku == "PN1" else f"{name} is a good part for battery packs. Rs 99 per pcs."
                c.execute("INSERT INTO products(id,name,category,url,status,description,updated_at,images,sku,unit,moq,"
                          "min_rate,max_rate) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (f"p{k}-{i}", name, cat, f"slug-{k}-{i}", "active", desc, db.iso(),
                           json.dumps([f"https://www.arambhika.com/zimg/1/{i}.jpg", f"https://www.arambhika.com/zimg/1/{i}b.jpg"]),
                           f"{sku}{k}", "pcs", 10, 760 if sku == "PN1" else 99, 760 if sku == "PN1" else 99))
            # a website product without a price: never used in a video
            c.execute("INSERT INTO products(id,name,category,url,status,description,updated_at,images,sku,unit) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (f"np{k}", "No Price Tape 12mm", "Tapes General Use", f"np-{k}", "active", "A tape.", db.iso(),
                       json.dumps(["https://www.arambhika.com/zimg/1/np.jpg"]), f"NP{k}", "pcs"))


def _no_codes(text: str) -> bool:
    """No SKU code, no minimum order, no 'Rs' sentence from the description."""
    return ("SKU" not in text and "Min order" not in text and "Minimum order" not in text and "Rs " not in text
            and not any(f"{sku}{k}" in text for _, _, sku in CATS for k in range(3)))


def test_facts_use_site_specs_price_and_premium():
    _setup()
    with db.connect() as c:
        p = dict(c.execute("SELECT * FROM products WHERE sku='PN10'").fetchone())
    f = autovideo.facts(p)
    assert ("Width", "26 mm") in f["specs"] and f["format"] == "18650"
    assert autovideo.size_line(f) == "Width 26 mm · Thickness 0.15 mm"
    assert "H-type strip (2P)" in autovideo.spec_line(f)
    assert f["price"] == "₹760 / kg" and not f["premium"]      # the unit the site's price sentence names
    slide = autovideo.product_slide(f)
    assert slide["lines"][0] == f["short"] and slide["price"] == "₹760 / kg" and _no_codes(json.dumps(slide))
    with db.connect() as c:
        k = dict(c.execute("SELECT * FROM products WHERE sku='PKT10'").fetchone())
    fk = autovideo.facts(k)
    assert fk["premium"] and fk["short"] == "Kapton Tape - 25mmX33mtr" and fk["price"] == "₹99 / pc"
    assert autovideo.is_premium({"name": "Epoxy sheet", "category": "Epoxy Premium"})
    assert not autovideo.is_premium({"name": "Premiumish wire", "category": "Wire"})
    db.set_setting("auto_premium_words", "premium, pure")
    assert autovideo.is_premium({"name": "Nickel Strip Pure 1P", "category": "Nickel Strip Pure"})
    assert autovideo.rupees(183.28) == "₹183.28" and autovideo.rupees(4350) == "₹4,350"
    assert autovideo.rupees(120000) == "₹1,20,000" and autovideo.rupees(69.6) == "₹69.60"
    assert autovideo.price_text({"min_rate": None}) == "" and autovideo.price_text({"min_rate": 0}) == ""
    assert autovideo.nice_name("CELL HOLDER 18650 (1X2)") == "Cell Holder 18650 (1X2)"
    assert autovideo.tidy_size("502*338*2MM") == "502 x 338 x 2 mm"
    assert autovideo.tidy_size("48mmX50mtr") == "48 mm x 50 m"
    assert "(" not in autovideo.clip("Nickel Strip Pure 2P(Honey Comb) Zig Zag", 26)


def test_every_kind_is_under_30_seconds_with_site_prices_and_no_codes():
    _setup()
    for kind in autovideo.KINDS:
        for seed in range(6):
            p = autovideo.plan_one(kind, db.now(), random.Random(seed), used=set())
            assert p, kind
            assert autovideo.total_seconds(p["slides"], p["per"]) <= 28 and p["per"] in nonai.PER_CHOICES
            assert (1 if p["kind"] == "spotlight" else 2) <= len(p["product_ids"]) <= 4 and len(set(p["product_ids"])) == len(p["product_ids"])
            text = json.dumps(p["slides"], ensure_ascii=False) + p["title"] + p["description"] + " ".join(p["tags"])
            assert _no_codes(text), text
            assert not any(i.startswith("np") for i in p["product_ids"])     # no price on the site: never used
            prices = [s["price"] for s in p["slides"] if s.get("price")]
            assert len(prices) == len(p["product_ids"]) and set(prices) <= {"₹99 / pc", "₹760 / kg"}
            for s in p["slides"]:
                if s.get("price"):
                    assert s["premium"] == ("(Premium)" in s["lines"][0] or s["id"] in
                                            {f"p0-{i}" for i, c in enumerate(CATS) if "Premium" in c[0]})
            import re
            words = " ".join(" ".join(s["lines"]) for s in p["slides"]) + " " + p["title"] + " " + p["description"]
            assert not re.search(r"\b\d+\s+(?:more\s+)?(?:battery\s+)?(?:pack\s+)?parts?\b", words, re.I), words
            assert p["title"].endswith("#Shorts") and len(p["title"]) <= 100
            assert p["tags"][0] == "Shorts" and 15 <= len(p["tags"]) <= 25
            if p["kind"] == "cross":   # parts from different categories, in pack-building order
                with db.connect() as c:
                    groups = [autovideo.group_of(c.execute("SELECT category FROM products WHERE id=?", (i,)).fetchone()[0])
                              for i in p["product_ids"]]
                assert len(set(groups)) == len(groups) >= 3
                order = [g for g, _, _ in autovideo.GROUPS]
                assert groups == sorted(groups, key=order.index)
            if p["kind"] == "compare":
                with db.connect() as c:
                    cats = {c.execute("SELECT category FROM products WHERE id=?", (i,)).fetchone()[0] for i in p["product_ids"]}
                assert len(cats) == 1


def test_plan_keeps_five_ahead_on_slots_with_kinds_and_no_repeats():
    _setup(n_copies=3)
    horizon = autovideo._end_of_tomorrow()
    ahead = max(5, len([t for t in autovideo._slot_times(db.now(), 20) if t < horizon]))
    assert autovideo.top_up() == ahead          # today's rest and all of tomorrow, at least 5
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM auto_plan ORDER BY slot_at")]
    assert len(rows) == ahead
    tomorrow = (datetime.now(config.TZ) + timedelta(days=1)).date()
    assert sum(1 for r in rows if datetime.fromisoformat(r["slot_at"]).astimezone(config.TZ).date() == tomorrow) == 4
    times = [datetime.fromisoformat(r["slot_at"]).astimezone(config.TZ) for r in rows]
    assert all((t.hour, t.minute) in autovideo.slots() for t in times) and times == sorted(times)
    for r, t in zip(rows, times):
        want = autovideo.kinds()[autovideo.slots().index((t.hour, t.minute))]
        assert want == autovideo.MIX and r["kind"] in autovideo.KINDS
    kinds = [r["kind"] for r in rows]
    assert all(a != b for a, b in zip(kinds, kinds[1:]))      # another type every time
    ids = [i for r in rows for i in json.loads(r["product_ids"])]
    assert len(ids) == len(set(ids))      # no product twice within the cooldown
    assert len({r["title"] for r in rows}) >= len(rows) - 1
    assert all(a["music"] != b["music"] for a, b in zip(rows, rows[1:]))
    assert autovideo.top_up() == 0
    autovideo.skip(rows[0]["id"])
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM auto_plan WHERE status='planned'").fetchone()[0] >= max(5, ahead - 1)


def test_run_now_makes_video_waits_for_approve_then_schedules(monkeypatch):
    _setup(n_copies=2)
    db.set_setting("auto_post", False)      # approve-first mode
    made = []

    async def fake_make(vid):
        video.ad_path(vid).parent.mkdir(parents=True, exist_ok=True)
        video.ad_path(vid).write_bytes(b"mp4")
        video.update(vid, status="ready", ad_status="done")
        made.append(vid)
    monkeypatch.setattr(nonai, "make", fake_make)
    client = TestClient(__import__("agent.web", fromlist=["app"]).app)
    client.post("/login", data={"password": "abcdefghij"})
    page = client.get("/videos/auto")
    assert page.status_code == 200 and "Coming up: today, tomorrow" in page.text and "Run now" in page.text
    assert "IST" in page.text
    r = client.post("/videos/auto/run", follow_redirects=False)
    assert r.status_code == 303
    import time
    for _ in range(50):   # the background task runs inside the app's loop
        if made:
            break
        time.sleep(0.05)
    assert made
    vid = made[0]
    v = video.get(vid)
    assert v["source"] == "slides" and json.loads(v["slides"])
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM video_posts").fetchone()[0] == 0   # nothing posts by itself
    for _ in range(50):
        if autovideo.waiting_ok():
            break
        time.sleep(0.05)
    assert [w["video_id"] for w in autovideo.waiting_ok()] == [vid]
    lib = client.get("/videos/library")
    assert "Approve ·" in lib.text and "IST" in lib.text
    r = client.post(f"/videos/{vid}/approve", follow_redirects=False)
    assert r.status_code == 303
    with db.connect() as c:
        post = c.execute("SELECT * FROM video_posts WHERE video_id=?", (vid,)).fetchone()
    assert post["status"] == "scheduled" and datetime.fromisoformat(post["post_at"]) > db.now()
    assert autovideo.waiting_ok() == []
    assert "Approved" in client.get("/videos/auto").text


def test_daily_tick_makes_today_and_tomorrow_and_respects_waiting_limit(monkeypatch):
    _setup(n_copies=3)
    started = []
    monkeypatch.setattr(autovideo, "_spawn", lambda pid, vid: started.append((pid, vid)))
    db.set_setting("auto_make_time", "00:00")
    today = datetime.now(config.TZ).date()
    with db.connect() as c:
        c.execute("DELETE FROM auto_plan")
    # plan from the start of today so today's slots exist
    start = datetime.combine(today, datetime.min.time(), config.TZ) - timedelta(minutes=1)
    rng, used = random.Random(1), set()
    for at in autovideo._slot_times(start, 6):
        p = autovideo.plan_one(autovideo.kind_for(at), at, rng, used)
        autovideo._insert(p)
        used.update(p["product_ids"])
    asyncio.run(autovideo.tick())
    todays = 2 * len(autovideo.slots())     # today's and tomorrow's (a day ahead)
    assert len(started) == todays
    with db.connect() as c:
        days = {datetime.fromisoformat(r[0]).astimezone(config.TZ).date() for r in c.execute(
            "SELECT slot_at FROM auto_plan WHERE status='making'")}
    assert days == {today, today + timedelta(days=1)}
    for _, vid in started:
        assert video.get(vid)["status"] == "making"
    # second tick: nothing new
    asyncio.run(autovideo.tick())
    assert len(started) == todays
    # waiting limit: with 8 waiting for OK, nothing new is made
    db.set_setting("auto_max_waiting", 1)
    for pid, vid in started:
        video.update(vid, status="ready")
    autovideo.sync_status()
    assert len(autovideo.waiting_ok()) == todays


def test_settings_change_types_and_replan():
    _setup(n_copies=2)
    autovideo.top_up()
    autovideo.save_settings(True, "10:00, 18:00", ["compare", "cross"], "06:30", 4, 6)
    assert autovideo.slots() == [(10, 0), (18, 0)] and autovideo.kinds() == ["compare", "cross"]
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM auto_plan WHERE status='planned' ORDER BY slot_at")]
    assert len(rows) == 5
    for r in rows:
        t = datetime.fromisoformat(r["slot_at"]).astimezone(config.TZ)
        assert (t.hour, t.minute) in [(10, 0), (18, 0)]
    before = rows[0]["product_ids"]
    autovideo.replan(rows[0]["id"])
    with db.connect() as c:
        assert c.execute("SELECT product_ids FROM auto_plan WHERE id=?", (rows[0]["id"],)).fetchone()[0] != before


def test_languages_per_slot_english_hindi_and_rotating_regional():
    from agent import lang
    _setup()
    day = datetime(2026, 12, 22, tzinfo=config.TZ)
    at = lambda h, m: day.replace(hour=h, minute=m)
    assert autovideo.lang_for(at(9, 0)) == "en" and autovideo.lang_for(at(17, 0)) == "en"
    assert autovideo.lang_for(at(13, 0)) == "hi"
    seen = {autovideo.lang_for(at(19, 30) + timedelta(days=d)) for d in range(7)}
    assert seen == set(lang.REGIONAL)                         # a new regional language each day, all 7 in a week
    autovideo.top_up()
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM auto_plan WHERE status='planned' ORDER BY slot_at")]
    for r in rows:
        assert r["lang"] == autovideo.lang_for(datetime.fromisoformat(r["slot_at"]))
        assert r["music"] in nonai.CATCHY
    autovideo.save_settings(True, "09:00, 13:00", ["showcase", "cross"], "07:00", 5, 8, ["ta", "rotate"], ["gu", "pa"])
    assert autovideo.lang_slots() == ["ta", "rotate"] and autovideo.regional() == ["gu", "pa"]
    assert autovideo.lang_for(at(9, 0)) == "ta" and autovideo.lang_for(at(13, 0)) in ("gu", "pa")


def test_auto_video_passes_its_language_to_the_maker(monkeypatch):
    _setup()
    db.set_setting("auto_langs", "hi")
    autovideo.top_up()
    got = {}
    real = nonai.create

    def create(*a, **k):
        got.update(k)
        return real(*a, **k)
    monkeypatch.setattr(nonai, "create", create)
    with db.connect() as c:
        pid = c.execute("SELECT id FROM auto_plan WHERE status='planned' ORDER BY slot_at LIMIT 1").fetchone()["id"]
    vid = autovideo.start(pid)
    assert got["language"] == "hi" and got["voice"] is True and video.get(vid)["lang"] == "hi"


def test_language_script_keeps_lines_and_drops_prices(monkeypatch):
    from agent import core, lang
    monkeypatch.setattr(config, "is_set", lambda name: True)

    class R:
        final = {"slides": [{"lines": ["निकल स्ट्रिप", "8 mm", "सिर्फ Rs 500 में"], "say": "बढ़िया निकल स्ट्रिप, सिर्फ ₹500"}],
                 "cta": "WhatsApp करें", "title": "निकल स्ट्रिप"}
    seen = {}

    async def run(task, system, messages, tools, ctx=None, **kw):
        seen.update(kw, system=system[0]["text"])
        return R()
    monkeypatch.setattr(core, "run", run)
    out = asyncio.run(lang.script([{"lines": ["Nickel Strip", "8 mm", ""]}, {"lines": ["Holder", "", ""]}], [3, 3], "hi"))
    assert seen["model"] == lang.MODEL and "Hindi" in seen["system"] and "price" in seen["system"]
    assert out["slides"][0]["lines"][:2] == ["निकल स्ट्रिप", "8 mm"] and out["slides"][0]["lines"][2] == ""
    assert "500" not in out["slides"][0]["say"]
    assert out["slides"][1]["lines"] == ["Holder", "", ""]          # missing answer: keep the English line


def _client():
    client = TestClient(__import__("agent.web", fromlist=["app"]).app)
    client.post("/login", data={"password": "abcdefghij"})
    return client


def _make_ready(vid, note=""):
    video.ad_path(vid).parent.mkdir(parents=True, exist_ok=True)
    video.ad_path(vid).write_bytes(b"mp4")
    video.update(vid, status="ready", ad_status="done", error=note)


def _planned_id():
    with db.connect() as c:
        return c.execute("SELECT id FROM auto_plan WHERE status='planned' ORDER BY slot_at LIMIT 1").fetchone()["id"]


def test_auto_post_schedules_made_video_by_itself_within_daily_cap(monkeypatch):
    _setup(n_copies=3)
    autovideo.top_up()
    assert autovideo.auto_posting()            # the default now (21 Dec 2026)
    db.set_setting("auto_daily_cap", 1)

    async def noop(vid):       # the video is already made below; make() then schedules it
        return None
    monkeypatch.setattr(nonai, "make", noop)
    for _ in range(3):
        pid = _planned_id()
        vid = autovideo.start(pid)
        _make_ready(vid)
        asyncio.run(autovideo.make(pid, vid))
    with db.connect() as c:
        posts = [dict(r) for r in c.execute("SELECT * FROM video_posts WHERE status='scheduled' ORDER BY post_at")]
    assert len(posts) == 3
    days = [datetime.fromisoformat(p["post_at"]).astimezone(config.TZ).date() for p in posts]
    assert len(set(days)) == 3                  # 1 a day: each on its own day
    assert autovideo.waiting_ok() == []


def test_held_video_with_missing_picture_is_not_posted_and_pause_unschedules(monkeypatch):
    _setup(n_copies=2)
    autovideo.top_up()

    async def noop(vid):
        return None
    monkeypatch.setattr(nonai, "make", noop)
    pid = _planned_id()
    vid = autovideo.start(pid)
    _make_ready(vid, "1 picture(s) could not be loaded and were left out.")
    asyncio.run(autovideo.make(pid, vid))
    w = autovideo.waiting_ok()
    assert [x["video_id"] for x in w] == [vid] and "could not be loaded" in w[0]["hold"]
    assert autovideo.schedule_waiting() == 0     # held: only his Approve posts it
    pid2 = _planned_id()
    vid2 = autovideo.start(pid2)
    _make_ready(vid2)
    asyncio.run(autovideo.make(pid2, vid2))
    with db.connect() as c:
        assert c.execute("SELECT status FROM video_posts WHERE video_id=?", (vid2,)).fetchone()["status"] == "scheduled"
    r = _client().post("/videos/auto/posting", data={"mode": "auto", "paused": "1", "daily_cap": "4",
                                                     "premium_words": "premium", "back_to": "/videos/schedule#posting"},
                       follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/videos/schedule")
    with db.connect() as c:
        assert c.execute("SELECT status FROM video_posts WHERE video_id=?", (vid2,)).fetchone()["status"] == "cancelled"
    assert not autovideo.auto_posting()
    autovideo.save_posting(True, False, 4)
    assert autovideo.schedule_waiting() == 1     # un-paused: it goes back on the schedule (the held one stays)


def test_product_that_lost_its_price_is_replanned_before_making():
    _setup(n_copies=2)
    autovideo.top_up()
    pid = _planned_id()
    first = json.loads(autovideo._row(pid)["product_ids"])[0]
    with db.connect() as c:
        c.execute("UPDATE products SET min_rate=NULL WHERE id=?", (first,))
    autovideo.start(pid)
    assert first not in json.loads(autovideo._row(pid)["product_ids"])


def test_change_type_and_language_of_one_planned_video_from_schedule_page():
    _setup(n_copies=2)
    autovideo.top_up()
    pid = _planned_id()
    client = _client()
    page = client.get("/videos/schedule")
    assert page.status_code == 200 and "Auto videos" in page.text and f'/videos/auto/{pid}/change' in page.text
    assert "Auto-post" in page.text
    r = client.post(f"/videos/auto/{pid}/change", data={"kind": "compare", "lang": "ta", "back_to": "/videos/schedule"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/videos/schedule")
    row = autovideo._row(pid)
    assert row["lang"] == "ta" and row["kind"] in ("compare", "showcase")
    before = row["product_ids"]
    autovideo.change(pid, row["kind"], "hi")     # language only: same products
    assert autovideo._row(pid)["lang"] == "hi" and autovideo._row(pid)["product_ids"] == before
    assert "Auto videos: posting" in client.get("/videos/auto").text


def test_price_tag_and_premium_header_are_drawn(tmp_path):
    from PIL import Image
    from agent import slideshow
    pic = tmp_path / "p.jpg"
    Image.new("RGB", (600, 600), (200, 120, 40)).save(pic)
    plain = slideshow.detail_card(["Kapton Tape", "Size 25 mm x 33 m", "Polyimide film tape"])
    tagged = slideshow.detail_card(["Kapton Tape", "Size 25 mm x 33 m", "Polyimide film tape"], "en", "₹183.28 / pc", True)
    assert len(tagged) == len(plain) + 2
    assert tagged[0].y < 200 and all(p.y + p.image.height <= slideshow.MID_H for p in tagged)
    job = {"slides": [{"path": str(pic), "lines": ["Kapton Tape", "Size 25 mm", ""], "price": "₹183.28 / pc",
                       "premium": True}], "per": 5, "lang": "hi"}
    frame = slideshow.still(job, 3.0)
    assert frame.size == (slideshow.W, slideshow.H)


def test_openings_rotate_and_videos_aim_for_20_seconds():
    _setup(n_copies=3)
    autovideo.top_up()
    for _ in range(4):
        autovideo.skip(_planned_id())
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM auto_plan ORDER BY id")]
    assert len({r["opening"] for r in rows}) >= 3          # varied, so they can be compared
    for r in rows:
        assert autovideo.total_seconds(json.loads(r["slides"]), r["per"]) <= 20 or r["per"] == min(nonai.PER_CHOICES)
        first = json.loads(r["slides"])[0]
        assert bool(first.get("price")) == (r["opening"] == "product")
    db.set_setting("auto_opening_pref", "benefit")
    picks = [autovideo._opening("showcase", random.Random(i)) for i in range(40)]
    assert picks.count("benefit") > 15


def test_hook_makes_first_slide_punch_in_fast(tmp_path):
    from PIL import Image
    from agent import slideshow
    pic = tmp_path / "p.jpg"
    Image.new("RGB", (500, 500), (10, 120, 200)).save(pic)
    job = {"slides": [{"path": str(pic), "lines": ["Kapton Tape", "Size 25 mm", "Film tape"], "price": "₹99 / pc"}] * 2,
           "per": 4, "lang": "en", "hook": True}
    slides = slideshow.build(job)
    assert slides[0].motion == "punch_in" and max(p.start for p in slides[0].pieces) <= 0.4
    assert slides[1].motion != "punch_in"
    assert slideshow.motion_window("punch_in", 0.25)[2] > slideshow.motion_window("zoom_in", 0.25)[2]


def test_indian_script_hashtags_keep_their_vowel_signs():
    from agent import ytmeta
    assert ytmeta._tag("बैटरी पार्ट्स") == "बैटरीपार्ट्स" and ytmeta._tag("#Nickel strip 8mm") == "NickelStrip8mm"


def test_results_report_averages_by_tag_and_suggestion_changes_a_slot(monkeypatch):
    from agent import youtube, ytstats
    _setup(n_copies=3)
    with db.connect() as c:
        c.execute("DELETE FROM auto_plan")
    now = db.now()
    views = {"hi": 300, "en": 50, "ta": 40}
    n = 0
    for code, v in views.items():
        for k in range(3):
            at = (now - timedelta(days=3 + k)).astimezone(config.TZ).replace(hour=13 if code == "hi" else 9, minute=0)
            p = autovideo.plan_one("showcase", at, random.Random(n), used=set(), language=code)
            pid = autovideo._insert(p)
            vid = nonai.create(p["title"], p["description"], "", p["slides"], [], p["music"], p["per"], language=code)
            _make_ready(vid)
            video.update(vid, youtube_id=f"yt{n}", status="published")
            with db.connect() as c:
                c.execute("UPDATE auto_plan SET status='made', video_id=? WHERE id=?", (vid, pid))
                c.execute("INSERT INTO video_posts(video_id,platform,post_at,status,created_at) VALUES(?,?,?,?,?)",
                          (vid, "youtube", db.iso(at.astimezone(timezone.utc)), "posted", db.iso()))
            n += 1
    by_id = {f"yt{i}": v for i, v in enumerate(x for x in views.values() for _ in range(3))}

    async def stats(ids):
        return {i: {"viewCount": str(by_id[i]), "likeCount": "2", "commentCount": "0"} for i in ids}

    async def watch(ids, start, end):
        raise PermissionError("Reconnect YouTube once to allow watch time (Analytics)")
    monkeypatch.setattr(youtube, "stats", stats)
    monkeypatch.setattr(youtube, "watch_time", watch)
    note = asyncio.run(ytstats.refresh())
    assert "Reconnect" in note
    rep = ytstats.report()
    assert rep["videos"] == 9
    langs = next(t for t in rep["tables"] if t["dim"] == "lang")["lines"]
    assert langs[0]["label"] == "Hindi" and langs[0]["views"] == 300
    sugg = [s for s in rep["suggestions"] if s["dim"] == "lang"]
    assert sugg and sugg[0]["value"] == "hi" and sugg[0]["slot"] == "09:00"
    page = _client().get("/videos/auto")
    assert "What gets views" in page.text and "Accept" in page.text
    r = _client().post("/videos/auto/suggestion", data={"key": sugg[0]["key"], "action": "accept"}, follow_redirects=False)
    assert r.status_code == 303
    assert autovideo.lang_slots()[0] == "hi"
    assert sugg[0]["key"] not in {s["key"] for s in ytstats.suggestions()}


def test_schedule_page_shows_reconnect_for_watch_time(monkeypatch):
    from agent import web
    _setup()
    config.set_values({"YOUTUBE_REFRESH_TOKEN": "r", "YOUTUBE_CLIENT_ID": "cid", "YOUTUBE_CLIENT_SECRET": "s"})

    async def status(force=False):
        return {"ok": True, "problems": [], "channel": {"title": "Arambhika"}, "can_watch_time": False}
    monkeypatch.setattr(web.youtube, "status", status)
    web._fast_cache.clear()
    page = _client().get("/videos/schedule")
    assert "Reconnect YouTube (for watch time)" in page.text and 'id="reconnect"' in page.text
    assert "yt-analytics.readonly" in page.text      # the sign-in link asks for the new right
    assert "/videos/schedule#reconnect" in _client().get("/videos/auto").text


def test_run_now_box_uses_chosen_type_language_and_save_only(monkeypatch):
    _setup(n_copies=2)

    async def noop(vid):
        return None
    monkeypatch.setattr(nonai, "make", noop)
    monkeypatch.setattr(autovideo, "_spawn", lambda pid, vid: None)
    client = _client()
    page = client.get("/videos/auto")
    assert "Make a video now" in page.text and "Save only" in page.text
    nxt = autovideo.next_planned()
    r = client.post("/videos/auto/run", data={"kind": "compare", "lang": "gu", "post": "save"}, follow_redirects=False)
    assert r.status_code == 303 and "Approve" in r.headers["location"].replace("%20", " ")
    row = autovideo._row(nxt["id"])
    assert row["lang"] == "gu" and row["kind"] in ("compare", "showcase") and row["status"] == "making"
    _make_ready(row["video_id"])
    asyncio.run(autovideo.make(nxt["id"], row["video_id"]))
    w = autovideo.waiting_ok()
    assert [x["video_id"] for x in w] == [row["video_id"]] and w[0]["hold"] == autovideo.SAVE_ONLY
    assert autovideo.schedule_waiting() == 0     # auto-post leaves a Save only video alone


def test_clean_and_replan_keeps_posted_and_rebuilds(monkeypatch):
    _setup(n_copies=3)
    monkeypatch.setattr(autovideo, "_spawn", lambda pid, vid: None)
    db.set_setting("auto_clean_21dec", True)
    autovideo.top_up()
    p1, p2 = _planned_id(), None
    v1 = autovideo.start(p1)
    _make_ready(v1)
    autovideo.sync_status()
    autovideo.approve(v1)                       # scheduled, not on YouTube yet
    p2 = _planned_id()
    v2 = autovideo.start(p2)
    _make_ready(v2)
    video.update(v2, status="published", youtube_id="yt2")
    with db.connect() as c:
        c.execute("UPDATE auto_plan SET status='made' WHERE id=?", (p2,))
        c.execute("INSERT INTO video_posts(video_id,platform,post_at,status,created_at) VALUES(?,?,?,?,?)",
                  (v2, "youtube", db.iso(), "posted", db.iso()))
    r = _client().post("/videos/auto/clean", data={"back_to": "/videos/schedule"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/videos/schedule")
    with db.connect() as c:
        assert c.execute("SELECT status FROM video_posts WHERE video_id=?", (v1,)).fetchone()[0] == "cancelled"
        assert c.execute("SELECT status FROM video_posts WHERE video_id=?", (v2,)).fetchone()[0] == "posted"
        assert c.execute("SELECT COUNT(*) FROM auto_plan WHERE status='planned'").fetchone()[0] >= 5
    assert video.get(v1)["status"] == "rejected" and video.get(v2)["status"] == "published"
    assert autovideo._row(p2)["status"] == "made" and autovideo._row(p1)["status"] == "skipped"


def test_one_time_clean_runs_on_first_tick(monkeypatch):
    _setup(n_copies=2)
    db.set_setting("auto_clean_21dec", False)
    monkeypatch.setattr(autovideo, "_spawn", lambda pid, vid: None)
    autovideo.top_up()
    first = _planned_id()
    asyncio.run(autovideo.tick())
    assert autovideo._row(first)["status"] == "skipped" and db.get_setting("auto_clean_21dec")
    again = _planned_id()
    asyncio.run(autovideo.tick())
    assert autovideo._row(again)["status"] in ("planned", "making")


def test_coming_up_lists_made_and_scheduled_videos_with_their_state(monkeypatch):
    _setup(n_copies=3)
    monkeypatch.setattr(autovideo, "_spawn", lambda pid, vid: None)
    autovideo.top_up()
    pid = _planned_id()
    vid = autovideo.start(pid)
    _make_ready(vid)
    autovideo.sync_status()
    autovideo.schedule_waiting()                 # auto-post: no tap
    v = autovideo.view()
    first = next(r for r in v["next"] if r["id"] == pid)
    assert first["state"][0] == "scheduled" and "by itself" in first["state"][1]
    assert any(r["state"][0] == "planned" for r in v["next"])
    page = _client().get("/videos/auto")
    assert "posts on YouTube" in page.text and "by itself" in page.text


def test_cell_format_follows_the_product_name():
    f = autovideo.facts({"id": "x", "name": "Nickel Strip Pure 2P(21700) 36.5*0.15 mm Fuse Type CD 22.5",
                         "category": "Nickel Strip Pure", "min_rate": 4600, "images": "[]",
                         "description": "Nickel Strip Pure 2P(32650) 36.5x0.15 mm Fuse Type CD 22.5 Type: H-type strip (2P) "
                                        "Cell format: 32650 Width: 36.5 mm Thickness: 0.15 mm Rs 4600 per KG."})
    assert ("Cell format", "21700") in f["specs"] and "32650" not in autovideo.spec_line(f)


def test_neighbouring_videos_differ_in_products_design_type_and_title():
    from agent import hooks, looks
    _setup(n_copies=3)
    rows, last = [], ""
    for i, at in enumerate(autovideo._slot_times(db.now(), 24)):
        p = autovideo.plan_one("mix", at, random.Random(i), used=set(), last_music=last)
        autovideo._insert(p)
        rows.append(p)
        last = p["music"]
    with db.connect() as c:
        fam = {r["id"]: hooks.family(r["category"]) for r in c.execute("SELECT id, category FROM products")}
    fams = [{fam[i] for i in p["product_ids"]} for p in rows]
    for a, b in zip(range(24), range(1, 24)):
        assert not fams[a] & fams[b], (fams[a], fams[b])            # no part family twice in a row
        for key in ("look", "kind", "music", "title"):
            assert rows[a][key] != rows[b][key]
        assert not rows[a]["hook"] or rows[a]["hook"] != rows[b]["hook"]
    assert {p["look"] for p in rows} == set(looks.KEYS) and {p["kind"] for p in rows} == set(autovideo.KINDS)
    assert {p["style"]["female"] for p in rows} == {True, False}
    for p in rows:
        assert len(p["hook"]) <= 38 and p["title"].count("{") == 0
        cross = p["kind"] == "cross"
        sizes = {f for s in p["slides"] if s.get("price") for f in autovideo.CELL_FORMATS if f in s["lines"][0]}
        assert not cross or len(sizes) <= 1                         # parts for one cell size go together


def test_guess_the_price_hides_the_price_until_the_countdown_ends(tmp_path):
    from PIL import Image
    from agent import slideshow
    _setup()
    p = autovideo.plan_one("guess", db.now(), random.Random(2), used=set())
    asks = [s for s in p["slides"] if s.get("reveal")]
    assert len(asks) == 2 and all(s["price"].startswith("₹") and s["sec"] >= 5 for s in asks)
    assert "₹" not in p["title"] and "guess" in p["description"].lower()
    pieces, _, _ = slideshow.slide_layout(asks[0]["lines"], price=asks[0]["price"], reveal=True)
    price = [x for x in pieces if x.end is None and x.start >= slideshow.REVEAL_AT]
    counts = [x for x in pieces if x.end is not None]
    assert len(price) == 1 and len(counts) == 4 and max(x.end for x in counts) <= price[0].start + 0.01


def test_every_look_draws_and_text_does_not_hide_the_price(tmp_path):
    from PIL import Image
    from agent import looks, slideshow
    pic = tmp_path / "p.jpg"
    Image.new("RGB", (800, 1000), (200, 120, 40)).save(pic)
    seen = set()
    for key in looks.KEYS:
        for flip in (False, True):
            job = {"slides": [{"path": str(pic), "lines": ["Did you know this?", "Kapton Tape", ""], "hook": True,
                               "sticker": "DID YOU KNOW?", "close": True, "sec": 3},
                              {"path": str(pic), "lines": ["Kapton Tape - 25mmX33mtr roll", "Size 25 mm x 33 m",
                                                           "Polyimide film tape"], "price": "₹183.28 / pc", "premium": True}],
                   "per": 4, "look": key, "flip": flip, "hook": True, "bpm": 120}
            seen.add(slideshow.still(job, 5.0).resize((27, 48)).tobytes())
            pieces, _, _ = slideshow.slide_layout(job["slides"][1]["lines"], "en", "₹183.28 / pc", True, looks.get(key),
                                                  None, above=looks.get(key).above != flip)
            boxes = sorted((x.y, x.y + x.image.height) for x in pieces)
            assert all(a[1] <= b[0] + 40 for a, b in zip(boxes, boxes[1:])) and boxes[-1][1] <= slideshow.MID_H
    assert len(seen) == 2 * len(looks.KEYS)


def test_pictures_change_on_the_beat_and_stay_under_30():
    from agent import slideshow
    got = slideshow.on_beat([3.1, 4.4, 5.0], 2.0, 120)
    assert got == [3.5, 4.5, 5.0]
    assert slideshow.on_beat([9.1, 9.1, 9.1], 2.0, 120) == [9.1, 9.1, 9.1]       # would pass the limit: left alone
    lengths, end, _ = slideshow.fit_lengths([3, 5, 5, 3], [2.0, 6.0, None, 1.0], 2.0)
    assert lengths[0] == 3 and lengths[1] > 6 and sum(lengths) + end <= 30


def test_new_style_replans_waiting_videos_once_and_keeps_posted(monkeypatch):
    _setup(n_copies=3)
    db.set_setting("auto_variety_31dec", False)
    db.set_setting("auto_kinds", "showcase, cross, showcase, cross")
    monkeypatch.setattr(autovideo, "_spawn", lambda pid, vid: None)
    autovideo.top_up()
    done, old = _planned_id(), None
    v = autovideo.start(done)
    _make_ready(v)
    video.update(v, status="published", youtube_id="yt")
    with db.connect() as c:
        c.execute("UPDATE auto_plan SET status='made' WHERE id=?", (done,))
    old = _planned_id()
    asyncio.run(autovideo.tick())
    assert autovideo.kinds() == ["mix"] * 4
    assert autovideo._row(done)["status"] == "made" and video.get(v)["status"] == "published"
    assert autovideo._row(old)["status"] == "skipped"
    new = _planned_id()
    asyncio.run(autovideo.tick())
    assert autovideo._row(new)["status"] != "skipped"
