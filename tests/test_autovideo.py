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
    with db.connect() as c:
        for k in range(n_copies):
            for i, (cat, name, sku) in enumerate(CATS):
                desc = NICKEL_DESC if sku == "PN1" else f"{name} is a good part for battery packs. Rs 99 per pcs."
                c.execute("INSERT INTO products(id,name,category,url,status,description,updated_at,images,sku,unit,moq) "
                          "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (f"p{k}-{i}", name, cat, f"slug-{k}-{i}", "active", desc, db.iso(),
                           json.dumps([f"https://www.arambhika.com/zimg/1/{i}.jpg", f"https://www.arambhika.com/zimg/1/{i}b.jpg"]),
                           f"{sku}{k}", "pcs", 10))


def _no_price(text: str) -> bool:
    return "Rs" not in text and "₹" not in text and "760" not in text and "99" not in text


def test_facts_use_site_specs_and_never_prices():
    _setup()
    with db.connect() as c:
        p = dict(c.execute("SELECT * FROM products WHERE sku='PN10'").fetchone())
    f = autovideo.facts(p)
    assert ("Width", "26 mm") in f["specs"] and f["format"] == "18650"
    assert autovideo.size_line(f) == "Width 26 mm · Thickness 0.15 mm"
    assert "H-type strip (2P)" in autovideo.spec_line(f)
    assert autovideo.code_line(f) == "SKU PN10 · Min order 10 pcs"
    assert all(_no_price(x) for x in (autovideo.size_line(f), autovideo.spec_line(f), f["use"]))
    assert autovideo.nice_name("CELL HOLDER 18650 (1X2)") == "Cell Holder 18650 (1X2)"
    assert autovideo.tidy_size("502*338*2MM") == "502 x 338 x 2 mm"
    assert autovideo.tidy_size("48mmX50mtr") == "48 mm x 50 m"
    assert "(" not in autovideo.clip("Nickel Strip Pure 2P(Honey Comb) Zig Zag", 26)


def test_every_kind_is_under_30_seconds_with_no_prices():
    _setup()
    for kind in autovideo.KINDS:
        for seed in range(6):
            p = autovideo.plan_one(kind, db.now(), random.Random(seed), used=set())
            assert p, kind
            n = len(p["slides"])
            assert n * p["per"] + 2 <= 28 and p["per"] in nonai.PER_CHOICES
            assert 2 <= len(p["product_ids"]) <= 4 and len(set(p["product_ids"])) == len(p["product_ids"])
            text = json.dumps(p["slides"]) + p["title"] + p["description"] + " ".join(p["tags"])
            assert _no_price(text), text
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
    assert autovideo.top_up() == 5
    with db.connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM auto_plan ORDER BY slot_at")]
    assert len(rows) == 5
    times = [datetime.fromisoformat(r["slot_at"]).astimezone(config.TZ) for r in rows]
    assert all((t.hour, t.minute) in autovideo.slots() for t in times) and times == sorted(times)
    for r, t in zip(rows, times):
        want = autovideo.kinds()[autovideo.slots().index((t.hour, t.minute))]
        assert r["kind"] == want or r["kind"] == "showcase"
    ids = [i for r in rows for i in json.loads(r["product_ids"])]
    assert len(ids) == len(set(ids))      # no product twice within the cooldown
    assert len({r["title"] for r in rows}) == 5
    assert all(a["music"] != b["music"] for a, b in zip(rows, rows[1:]))
    assert autovideo.top_up() == 0
    autovideo.skip(rows[0]["id"])
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM auto_plan WHERE status='planned'").fetchone()[0] == 5


def test_run_now_makes_video_waits_for_approve_then_schedules(monkeypatch):
    _setup(n_copies=2)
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
    assert page.status_code == 200 and "Next 5 planned" in page.text and "Run now" in page.text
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


def test_daily_tick_makes_only_todays_and_respects_waiting_limit(monkeypatch):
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
    todays = len(autovideo.slots())
    assert len(started) == todays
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
