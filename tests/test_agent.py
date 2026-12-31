import asyncio
import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from agent import auth, brain, config, db, guard, replies, whatsapp


def payload(text="Hi, price of 18650 cells?", wa_id="wamid.1", sender="919999900001"):
    return {"entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "111"},
        "contacts": [{"wa_id": sender, "profile": {"name": "Ravi"}}],
        "messages": [{"from": sender, "id": wa_id, "type": "text", "text": {"body": text}}]}}]}]}


def sign(body: bytes) -> str:
    return "sha256=" + hmac.new(b"testsecret", body, hashlib.sha256).hexdigest()


def test_signature():
    body = b'{"a":1}'
    assert whatsapp.valid_signature(body, sign(body))
    assert not whatsapp.valid_signature(body, "sha256=bad")
    assert not whatsapp.valid_signature(body, None)


    # Meta's newer account model can deliver our own business number under a second id; never drop those.
    p = payload()
    p["entry"][0]["changes"][0]["value"]["metadata"]["phone_number_id"] = "222"
    msgs = whatsapp.parse(p)
    assert len(msgs) == 1 and msgs[0].number_id == "222"
    assert whatsapp.summarize(p) == {"messages": 1, "statuses": 0, "number_ids": ["222"], "fields": [""]}


def test_normalize_phone():
    assert guard.normalize_phone("+91 98765-43210") == "919876543210"
    assert guard.normalize_phone("9876543210") == "919876543210"


def fake_brain(reply="Yes, we have 18650 cells.", score=80, needs_human=False):
    async def _draft(phone, test_question=None):
        return {"reply": reply, "intent": "price", "lead_score": score, "lead_reason": "asked price",
                "needs_human": needs_human, "customer_name": "", "summary": "Wants 18650 cells", "usage": {}}
    return _draft


def run(coro):
    return asyncio.run(coro)


def test_inbound_creates_pending_draft_and_lead(monkeypatch):
    monkeypatch.setattr(brain, "draft_reply", fake_brain())
    sent = []

    async def fake_send(phone, text):
        sent.append((phone, text))
        return True, "wamid.out", ""

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(whatsapp, "send_text", fake_send)
    monkeypatch.setattr(whatsapp, "mark_read", noop)
    msg = whatsapp.parse(payload())[0]
    run(replies.handle_inbound(msg))
    run(replies.handle_inbound(msg))  # duplicate webhook is ignored
    rows = db.history("919999900001")
    assert [r["direction"] for r in rows] == ["in", "out"]
    assert rows[1]["status"] == "pending"
    assert sent == []  # approval mode: nothing sent
    assert db.get_contact("919999900001")["lead_score"] == 80
    with db.connect() as c:
        levels = {r["level"] for r in c.execute("SELECT level FROM notifications")}
    assert {"lead", "approval"} <= levels

    # Approving is blocked while the number is not on the test list
    ok, reason = run(replies.send(rows[1]["id"], manual=True))
    assert not ok and "test list" in reason
    db.set_setting("allowlist", ["919999900001"])
    ok, _ = run(replies.send(rows[1]["id"], manual=True))
    assert ok and sent == [("919999900001", "Yes, we have 18650 cells.")]


def test_auto_mode_sends_and_respects_kill_switch(monkeypatch):
    monkeypatch.setattr(brain, "draft_reply", fake_brain())
    sent = []

    async def fake_send(phone, text):
        sent.append(text)
        return True, "", ""

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(whatsapp, "send_text", fake_send)
    monkeypatch.setattr(whatsapp, "mark_read", noop)
    db.set_setting("mode", "auto")
    db.set_setting("allowlist", ["919999900001"])
    run(replies.handle_inbound(whatsapp.parse(payload(wa_id="a1"))[0]))
    assert len(sent) == 1
    db.set_setting("kill_switch", True)
    run(replies.handle_inbound(whatsapp.parse(payload(wa_id="a2"))[0]))
    assert len(sent) == 1
    assert db.history("919999900001")[-1]["status"] == "pending"


def test_stop_opts_out(monkeypatch):
    async def noop(*a, **k):
        return None
    monkeypatch.setattr(whatsapp, "mark_read", noop)
    run(replies.handle_inbound(whatsapp.parse(payload(text="STOP", wa_id="s1"))[0]))
    assert db.get_contact("919999900001")["opted_out"] == 1
    ok, reason = guard.can_send("919999900001", manual=True)
    assert not ok and "STOP" in reason


def test_build_messages_merges_and_starts_with_user():
    db.upsert_contact("91888")
    db.add_message("91888", "out", "Hello from us", "sent", "agent")
    db.add_message("91888", "in", "hi", "received", "customer", wa_id="x1")
    db.add_message("91888", "in", "price?", "received", "customer", wa_id="x2")
    db.add_message("91888", "out", "draft", "pending", "agent")
    msgs = brain.build_messages("91888")
    assert msgs == [{"role": "user", "content": "hi\nprice?"}]


def test_dashboard_login_flow(monkeypatch):
    from agent import web
    monkeypatch.setattr(auth, "setup_code_ok", lambda code: code == "GOOD")
    with TestClient(web.app, base_url="https://testserver") as client:
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/setup"
        r = client.post("/setup", data={"code": "BAD", "password": "abcdefghij", "password2": "abcdefghij"})
        assert r.status_code == 400
        r = client.post("/setup", data={"code": "GOOD", "password": "abcdefghij", "password2": "abcdefghij"})
        assert r.status_code == 200 and "Welcome" in r.text
        for page in ["/", "/alerts", "/chats", "/approvals", "/leads", "/kb", "/products", "/kb/products", "/videos", "/videos/setup", "/youtube", "/activity", "/settings", "/keys"]:
            assert client.get(page).status_code == 200, page
        client.post("/logout")
        client.cookies.clear()
        assert client.get("/kb", follow_redirects=False).status_code == 303
        assert client.post("/login", data={"password": "wrong"}).status_code == 401
        assert client.post("/login", data={"password": "abcdefghij"}).status_code == 200


def test_dashboard_opens_without_password_by_default():
    from agent import web
    assert db.DEFAULT_SETTINGS["login_required"] is False
    db.set_setting("login_required", False)
    config.set_values({"HEYGEN_API_KEY": "hg-secret-value"})
    with TestClient(web.app, base_url="https://testserver") as client:
        for page in ["/chats", "/kb", "/settings", "/keys", "/videos/library"]:
            assert client.get(page, follow_redirects=False).status_code == 200, page
        assert client.get("/login", follow_redirects=False).headers["location"] == "/"
        assert client.get("/setup", follow_redirects=False).headers["location"] == "/"
        keys = client.get("/keys").text
        assert "hg-secret-value" not in keys and "sk-test" not in keys
        assert "Log out" not in client.get("/chats").text
        # Meta webhook still needs a valid signature with the password off
        assert client.post("/webhook/whatsapp", content=json.dumps(payload()).encode()).status_code == 401


def test_password_can_be_turned_back_on_and_off():
    from agent import web
    db.set_setting("login_required", False)
    with TestClient(web.app, base_url="https://testserver") as client:
        r = client.post("/settings/login", data={"on": "1", "password": "short", "password2": "short"})
        assert "10+" in r.text and not auth.login_required()
        r = client.post("/settings/login", data={"on": "1", "password": "abcdefghij", "password2": "abcdefghij"})
        assert auth.login_required() and client.get("/kb", follow_redirects=False).status_code == 200
        client.cookies.clear()
        assert client.get("/kb", follow_redirects=False).headers["location"] == "/login"
        assert client.post("/settings/login", data={"on": "0"}, follow_redirects=False).headers["location"] == "/login"
        assert auth.login_required()
        client.post("/login", data={"password": "abcdefghij"})
        client.post("/settings/login", data={"on": "0"})
        assert not auth.login_required()
        client.cookies.clear()
        assert client.get("/kb", follow_redirects=False).status_code == 200
        # Turning it on again with the old password saved needs no new one
        client.post("/settings/login", data={"on": "1"})
        assert auth.login_required() and auth.check_secret("abcdefghij", db.get_setting("password_hash"))


def test_webhook_requires_signature(monkeypatch):
    from agent import web
    seen = []

    async def fake_handle(msg):
        seen.append(msg.text)
    monkeypatch.setattr(replies, "handle_inbound", fake_handle)
    with TestClient(web.app) as client:
        body = json.dumps(payload()).encode()
        assert client.post("/webhook/whatsapp", content=body).status_code == 401
        r = client.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body)})
        assert r.status_code == 200
        token = config.get("WA_VERIFY_TOKEN")
        r = client.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": token, "hub.challenge": "42"})
        assert r.text == "42"
    assert seen == ["Hi, price of 18650 cells?"]
    hook = db.get_setting("last_webhook")
    assert hook["messages"] == 1 and hook["number_ids"] == ["111"]


def test_keys_page_never_shows_values(monkeypatch):
    from agent import web
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        client.post("/keys", data={"HEYGEN_API_KEY": "hg-secret-value"})
        assert config.get("HEYGEN_API_KEY") == "hg-secret-value"
        assert "hg-secret-value" not in client.get("/keys").text
        assert "sk-test" not in client.get("/keys").text


def test_unverified_price_is_not_sent(monkeypatch):
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,min_rate,status,updated_at) VALUES('p1','Nickel strip','Nickel',120,'active',?)", (db.iso(),))
    assert brain.unverified_prices("Price is Rs 120 per kg") == []
    assert brain.unverified_prices("Only ₹99 today") == ["₹99"]
    monkeypatch.setattr(brain, "draft_reply", fake_brain(reply="Special price Rs 95 for you"))
    sent = []

    async def fake_send(phone, text):
        sent.append(text)
        return True, "", ""

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(whatsapp, "send_text", fake_send)
    monkeypatch.setattr(whatsapp, "mark_read", noop)
    db.set_setting("allowlist", ["919999900001"])
    run(replies.handle_inbound(whatsapp.parse(payload(wa_id="pr1"))[0]))
    assert sent == [replies.SAFE_PRICE_REPLY]


def test_password_reset_by_whatsapp(monkeypatch):
    import re
    from agent import web
    db.set_setting("password_hash", auth.hash_secret("old-password-1"))
    db.set_setting("allowlist", ["919999900001"])
    sent = []

    async def fake_send(phone, text):
        sent.append((phone, text))
        return True, "wamid.out", ""
    monkeypatch.setattr(whatsapp, "send_text", fake_send)
    monkeypatch.setattr(whatsapp, "mark_read", lambda wa_id: asyncio.sleep(0))

    # A stranger sending RESET gets no code.
    run(replies.handle_inbound(whatsapp.parse(payload(text="reset", wa_id="r0", sender="918888800002"))[0]))
    assert not any("reset code" in t for _, t in sent)

    run(replies.handle_inbound(whatsapp.parse(payload(text="RESET", wa_id="r1"))[0]))
    assert len(sent) == 1 and sent[0][0] == "919999900001"
    code = re.search(r"\*(\d{8})\*", sent[0][1]).group(1)
    assert db.get_setting("owner_phone") == "919999900001"
    run(replies.handle_inbound(whatsapp.parse(payload(text="RESET", wa_id="r2"))[0]))
    assert len(sent) == 1  # no second code within a minute

    with TestClient(web.app, base_url="https://testserver") as client:
        assert "Forgot password" in client.get("/login").text
        assert client.get("/reset").status_code == 200
        r = client.post("/reset", data={"code": "00000000", "password": "new-password-1", "password2": "new-password-1"})
        assert r.status_code == 400
        r = client.post("/reset", data={"code": code, "password": "new-password-1", "password2": "new-password-1"})
        assert r.status_code == 200 and "New password saved" in r.text
        client.cookies.clear()
        # The code works only once.
        r = client.post("/reset", data={"code": code, "password": "other-password", "password2": "other-password"})
        assert r.status_code == 400
        assert client.post("/login", data={"password": "old-password-1"}).status_code == 401
        assert client.post("/login", data={"password": "new-password-1"}).status_code == 200


def test_reset_code_dies_after_wrong_tries():
    code = auth.new_reset_code()
    for _ in range(auth.RESET_MAX_TRIES):
        assert not auth.use_reset_code("12345678" if code != "12345678" else "87654321")
    assert not auth.use_reset_code(code)


def test_design_files_failed_answer_is_not_cached():
    from fastapi.testclient import TestClient
    from agent import web
    with TestClient(web.app, base_url="https://testserver") as client:
        assert "max-age=604800" in client.get("/static/style.css").headers["cache-control"]
        assert client.get("/static/missing.css").headers["cache-control"] == "no-store"


def test_design_is_inside_the_page():
    """Browser add-ons can empty files from an "ads." address, so pages must not need separate CSS files."""
    from fastapi.testclient import TestClient
    from agent import web
    db.set_setting("login_required", "")
    with TestClient(web.app, base_url="https://testserver") as client:
        for path in ("/architecture", "/login"):
            page = client.get(path).text
            assert "stylesheet" not in page and "--brand:#0f766e" in page
