from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from agent import config, costs, db, video


def _now():
    return datetime(2026, 12, 17, 15, 0, tzinfo=config.TZ)


def _usage(ts, usd):
    with db.connect() as c:
        c.execute("INSERT INTO usage(ts,task,model,input,output,cache_read,cache_write,usd) VALUES(?,?,?,?,?,?,?,?)",
                  (costs._utc(ts), "reply", "claude-opus-5-5", 1, 1, 0, 0, usd))


def test_summary_periods_and_totals():
    now = _now()
    _usage(now - timedelta(hours=1), 0.50)          # today
    _usage(now - timedelta(days=3), 1.00)           # this week
    _usage(now - timedelta(days=10), 2.00)          # this month only
    _usage(now - timedelta(days=20), 4.00)          # last month
    costs.add_heygen("h1", "Nickel strip", 30, "avatar_iii", )
    with db.connect() as c:
        c.execute("UPDATE costs SET ts=? WHERE ref='heygen:h1'", (costs._utc(now - timedelta(hours=2)),))
    s = costs.summary(now)
    rows = {r["key"]: r for r in s["rows"]}
    assert round(rows["claude"]["today"], 2) == 0.50
    assert round(rows["claude"]["week"], 2) == 1.50
    assert round(rows["claude"]["month"], 2) == 3.50
    assert round(rows["heygen"]["today"], 3) == round(0.99 / 2, 3)
    assert round(rows["droplet"]["today"], 4) == round(12 / 31, 4)
    assert round(rows["droplet"]["week"], 4) == round(7 * 12 / 31, 4)
    assert round(rows["droplet"]["month"], 4) == round(17 * 12 / 31, 4)
    assert s["totals"]["month"] == round(sum(r["month"] for r in s["rows"]), 4)


def test_heygen_recorded_once():
    costs.add_heygen("h2", "A", 60, "avatar_iv")
    costs.add_heygen("h2", "A", 60, "avatar_iv")
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*), SUM(usd) FROM costs").fetchone()[:] == (1, 4.83)


def test_whatsapp_first_thousand_free(monkeypatch):
    monkeypatch.setattr(costs, "WA_FREE_PER_MONTH", 2)
    now = _now()
    for i in range(4):
        db.add_message("919800000000", "out", f"hi {i}", "sent", "agent")
    with db.connect() as c:
        c.execute("UPDATE messages SET created_at=?", (costs._utc(now - timedelta(hours=1)),))
    usd, n, paid = costs.whatsapp(*costs.periods(now)["month"])
    assert (n, paid) == (4, 2)
    assert round(usd, 6) == round(2 * 0.115 / 90, 6)


def test_backfill_old_videos():
    with db.connect() as c:
        c.execute("INSERT INTO videos(day,title,script,status,heygen_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                  ("2026-12-15", "Old", "word " * 46, "published", "old1", db.iso(), db.iso()))
    costs.backfill_heygen()
    costs.backfill_heygen()
    with db.connect() as c:
        rows = c.execute("SELECT usd FROM costs WHERE ref='heygen:old1'").fetchall()
    assert len(rows) == 1 and rows[0][0] == costs.heygen_usd(video.est_seconds("word " * 46), "avatar_iii")


def test_costs_page_and_save():
    from agent import web
    db.set_setting("login_required", False)
    with TestClient(web.app) as client:
        r = client.get("/costs")
        assert r.status_code == 200
        assert "Claude (Anthropic API)" in r.text and "Server (DigitalOcean)" in r.text and "This month" in r.text
        r = client.post("/costs", data={"droplet_monthly_usd": "18", "usd_to_inr": "85"}, follow_redirects=False)
        assert r.status_code in (302, 303)
    assert costs.setting("droplet_monthly_usd") == 18 and costs.setting("usd_to_inr") == 85
