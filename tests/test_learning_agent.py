import asyncio
import json

from fastapi.testclient import TestClient

from agent import auth, brain, core, db, jobs, library, replies, tools, whatsapp


def run(coro):
    return asyncio.run(coro)


def payload(text, wa_id, sender="919999900001"):
    return {"entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "111"},
        "contacts": [{"wa_id": sender, "profile": {"name": "Ravi"}}],
        "messages": [{"from": sender, "id": wa_id, "type": "text", "text": {"body": text}}]}}]}]}


def setup_send(monkeypatch):
    sent = []

    async def fake_send(phone, text):
        sent.append(text)
        return True, f"out{len(sent)}", ""

    async def fake_media(phone, path, mime, caption="", filename=""):
        sent.append(f"FILE {filename} {caption}")
        return True, f"m{len(sent)}", ""

    async def noop(*a, **k):
        return None
    monkeypatch.setattr(whatsapp, "send_text", fake_send)
    monkeypatch.setattr(whatsapp, "send_media", fake_media)
    monkeypatch.setattr(whatsapp, "mark_read", noop)
    monkeypatch.setattr(replies, "BUBBLE_GAP_SECONDS", 0)
    db.set_setting("allowlist", ["919999900001"])
    return sent


def add_product():
    with db.connect() as c:
        c.execute("INSERT INTO products(id,name,category,url,min_rate,stock,status,description,updated_at) VALUES"
                  "('p1','Nickel Strip 0.15mm','Nickel','nickel-strip',120,50,'active','Pure nickel 8mm wide',?)", (db.iso(),))


def test_agent_looks_up_answers_all_and_asks_saurabh(monkeypatch, claude):
    add_product()
    fid = library.add_file("p1", "strip.jpg", b"jpgdata", "Nickel strip photo")
    sent = setup_send(monkeypatch)
    fake = claude(
        [("search_products", {"query": "nickel strip 0.15"}), ("search_knowledge", {"query": "delivery Pune"})],
        [("ask_saurabh", {"question": "Delivery time to Pune for 20 kg nickel strip?", "customer_words": "Pune delivery?"}),
         ("send_file", {"file_id": fid}), ("save_customer_note", {"note": "Pune, battery pack maker"})],
        [("reply", {"messages": ["Ji, 0.15mm nickel strip available hai, Rs 120 list price (GST extra).",
                                 "Pune delivery time main team se confirm karke batata hoon. Kitna kg chahiye?"],
                    "language": "hinglish", "intent": "price", "lead_score": 75, "lead_reason": "asked price and qty",
                    "needs_human": False, "customer_name": "Ravi", "summary": "Pune pack maker, nickel strip"})],
    )
    run(replies.handle_inbound(whatsapp.parse(payload("nickel strip 0.15 rate? Pune delivery kitne din? photo bhejo", "w1"))[0]))

    assert sent[0] == ("Ji, 0.15mm nickel strip available hai, Rs 120 list price (GST extra).\n\n"
                       "Pune delivery time main team se confirm karke batata hoon. Kitna kg chahiye?")  # one message
    assert sent[1].startswith("FILE strip.jpg") and len(sent) == 2
    # tool results went back to Claude
    first_results = json.dumps(fake.requests[1]["messages"][-1]["content"])
    assert "Nickel Strip 0.15mm" in first_results and "Rs 120" in first_results
    with db.connect() as c:
        q = c.execute("SELECT * FROM questions").fetchone()
        assert q["phone"] == "919999900001" and "Pune" in q["question"]
        assert c.execute("SELECT COUNT(*) FROM usage").fetchone()[0] == 3
    assert "Pune" in db.get_contact("919999900001")["notes"]
    out = [m for m in db.history("919999900001") if m["direction"] == "out"]
    assert json.loads(out[0]["meta"])["trace"][0].startswith("search_products")


def test_answering_a_question_sends_and_teaches(monkeypatch):
    sent = setup_send(monkeypatch)
    db.upsert_contact("919999900001", "Ravi")
    db.add_message("919999900001", "in", "Pune delivery?", "received", "customer", wa_id="i1")
    qid = tools.add_question("919999900001", "Delivery time to Pune?")
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    from agent import web
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        assert "Delivery time to Pune?" in client.get("/questions").text
        client.post(f"/questions/{qid}/answer", data={"answer": "Pune: 3-4 days by road transport.", "send": "1", "save": "1"})
        assert client.get("/chats/919999900001").status_code == 200
    assert sent == ["Pune: 3-4 days by road transport."]
    assert "Pune: 3-4 days" in brain.knowledge_text()


def test_teach_box_saves_for_next_time(monkeypatch):
    setup_send(monkeypatch)
    db.upsert_contact("919999900001")
    db.add_message("919999900001", "in", "MOQ kitna hai?", "received", "customer", wa_id="i2")
    mid = db.add_message("919999900001", "out", "Team will confirm.", "sent", "agent")
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    from agent import web
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        client.post(f"/messages/{mid}/teach", data={"answer": "MOQ is 1 kg for nickel strip."})
    with db.connect() as c:
        row = c.execute("SELECT * FROM kb WHERE body LIKE 'MOQ is 1 kg%'").fetchone()
    assert row["title"] == "MOQ kitna hai?" and row["active"] == 1
    assert "MOQ is 1 kg" in brain._system("919999900001", "moq")[1]["text"]


def test_price_line_removed_rest_kept(monkeypatch, claude):
    add_product()
    sent = setup_send(monkeypatch)
    claude([("reply", {"messages": ["Yes we have it.\nSpecial rate Rs 99 for you.", "Which width do you need?"],
                       "language": "english", "intent": "price", "lead_score": 50, "lead_reason": "",
                       "needs_human": False, "customer_name": "", "summary": ""})])
    run(replies.handle_inbound(whatsapp.parse(payload("nickel strip price", "w2"))[0]))
    assert sent == ["Yes we have it.\n\nWhich width do you need?\n\n" + replies.PRICE_CONFIRM_LINE]
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 1


def test_budget_stops_agent(monkeypatch, claude):
    sent = setup_send(monkeypatch)
    fake = claude()
    db.set_setting("claude_monthly_budget_usd", 1)
    with db.connect() as c:
        c.execute("INSERT INTO usage(ts,task,model,input,output,cache_read,cache_write,usd) VALUES(?,?,?,?,?,?,?,?)",
                  (db.iso(), "whatsapp", "claude-opus-5-5", 0, 0, 0, 0, 1.5))
    run(replies.handle_inbound(whatsapp.parse(payload("hi", "w3"))[0]))
    assert sent == [] and fake.requests == []
    with db.connect() as c:
        assert "budget" in c.execute("SELECT text FROM notifications ORDER BY id DESC").fetchone()["text"]


def test_plain_text_is_nudged_to_final_tool(claude):
    fake = claude("Hello there!", [("reply", {"messages": ["Hello! How can I help?"], "language": "english",
                                               "intent": "greeting", "lead_score": 5, "lead_reason": "",
                                               "needs_human": False, "customer_name": "", "summary": ""})])
    r = run(brain.draft_reply(None, "hi"))
    assert r["messages"] == ["Hello! How can I help?"]
    assert "reply tool" in fake.requests[1]["messages"][-1]["content"]


def test_nightly_review_suggests_but_does_not_activate(claude):
    db.upsert_contact("919999900001")
    db.add_message("919999900001", "in", "GST bill milega?", "received", "customer", wa_id="i3")
    db.add_message("919999900001", "out", "Haan ji, GST bill milega.", "sent", "saurabh")
    claude([("suggest_knowledge", {"title": "Do you give a GST bill?", "answer": "Yes, every order gets a GST invoice."})],
           [("done", {"summary": "1 item"})])
    assert run(jobs.nightly_review()) == "1 suggestion(s)"
    with db.connect() as c:
        row = c.execute("SELECT * FROM kb WHERE title='Do you give a GST bill?'").fetchone()
    assert row["active"] == 0
    assert "GST invoice" not in brain.knowledge_text()


def test_cost_is_estimated():
    from types import SimpleNamespace
    u = SimpleNamespace(input_tokens=1_000_000, output_tokens=100_000, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    assert abs(core.cost("claude-opus-5-5", u) - 6.0) < 1e-9


def test_reply_cap_counts_replies_not_bubbles_and_spares_test_numbers(monkeypatch, claude):
    sent = setup_send(monkeypatch)
    db.set_setting("max_replies_per_number_per_day", 1)
    final = ("reply", {"messages": ["Hi!", "How can I help?"], "language": "english", "intent": "greeting",
                       "lead_score": 1, "lead_reason": "", "needs_human": False, "customer_name": "", "summary": ""})
    claude([final], [final])
    db.set_setting("audience", "everyone")
    db.set_setting("allowlist", [])
    run(replies.handle_inbound(whatsapp.parse(payload("hello", "c1", sender="919999900002"))[0]))
    assert sent == ["Hi!\n\nHow can I help?"]        # parts joined into one message
    assert db.replies_today("919999900002") == 1
    db.set_setting("allowlist", ["919999900001"])
    run(replies.handle_inbound(whatsapp.parse(payload("hello", "c2"))[0]))
    assert len(sent) == 2                               # test number not limited


def test_empty_reply_sends_nothing_and_alerts(monkeypatch, claude):
    sent = setup_send(monkeypatch)
    claude([("reply", {"messages": [], "language": "english", "intent": "greeting", "lead_score": 1,
                       "lead_reason": "", "needs_human": False, "customer_name": "", "summary": ""})])
    run(replies.handle_inbound(whatsapp.parse(payload("hello", "e1"))[0]))
    assert sent == []
    with db.connect() as c:
        assert "no reply" in c.execute("SELECT text FROM notifications ORDER BY id DESC").fetchone()["text"]


def test_server_takes_back_whatsapp_webhook(monkeypatch):
    import httpx
    from agent import config as cfg, web
    cfg.set_values({"META_APP_SECRET": "testsecret"})
    posted = []

    def handler(req: httpx.Request):
        p = req.url.path
        if p.endswith("/debug_token"):
            return httpx.Response(200, json={"data": {"app_id": "APP", "is_valid": True, "granular_scopes": [
                {"scope": "whatsapp_business_management", "target_ids": ["W1", "W2"]}]}})
        if p.endswith("/APP/subscriptions") and req.method == "GET":
            return httpx.Response(200, json={"data": [{"object": "whatsapp_business_account",
                                                       "callback_url": "https://agent.example/webhook/whatsapp",
                                                       "fields": [{"name": "messages"}]}]})
        if p.endswith("/W1/subscribed_apps") and req.method == "GET":   # hijacked by an old bot
            return httpx.Response(200, json={"data": [{"whatsapp_business_api_data": {"name": "Arambhika Chat Agent", "id": "APP"},
                                                       "override_callback_uri": "https://old-laptop.lhr.life/webhook"}]})
        if p.endswith("/W2/subscribed_apps") and req.method == "GET":   # our app not subscribed at all
            return httpx.Response(200, json={"data": [{"whatsapp_business_api_data": {"name": "Zoho", "id": "Z"}}]})
        if p.endswith("/W1/phone_numbers"):
            return httpx.Response(200, json={"data": [{"id": cfg.get("WA_PHONE_NUMBER_ID") or "111",
                                                       "display_phone_number": "+91 xxxxx 5821"}]})
        if p.endswith("/W2/phone_numbers"):
            return httpx.Response(200, json={"data": []})
        if p.endswith("/subscribed_apps") and req.method == "POST":
            posted.append((p, req.content.decode()))
            return httpx.Response(200, json={"success": True})
        raise AssertionError(p)
    real = httpx.AsyncClient
    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    db.set_setting("public_webhook_url", "https://agent.example/webhook/whatsapp")
    assert run(web.check_webhook()).startswith("Fixed WhatsApp delivery")
    assert [p for p, _ in posted] == ["/v26.0/W1/subscribed_apps", "/v26.0/W2/subscribed_apps"]
    assert "override_callback_uri=https%3A%2F%2Fagent.example%2Fwebhook%2Fwhatsapp" in posted[0][1]
    check = db.get_setting("webhook_check")
    assert check["ok"] and any("Zoho" in line for line in check["lines"])


def test_activity_page_shows_health(monkeypatch):
    db.log("error", "Reply for 91 failed: boom")
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    from agent import web
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        r = client.get("/activity?kind=problems")
    assert "boom" in r.text and "Last WhatsApp received" in r.text


def load_real_nickel_products():
    from pathlib import Path
    rows = json.loads((Path(__file__).parent / "data" / "nickel_products.json").read_text())
    with db.connect() as c:
        for r in rows:
            c.execute("INSERT INTO products(id,name,category,url,min_rate,max_rate,stock,status,unit,description,updated_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (r["id"], r["name"], r["category"], r["url"], r["min_rate"],
                                                      r["max_rate"], r["stock"], r["status"], r["unit"], r["description"],
                                                      db.iso()))
    return rows


def test_saurabhs_questions_find_real_products():
    load_real_nickel_products()
    names = lambda q: [r["name"] for r in tools.search_products_rows(q, 15)]
    assert all("Pure" in n for n in names("Pure nickel")[:5])
    assert names("Pure nickel .15mm")[0].startswith("Nickel Strip Pure") and "0.15" in names("Pure nickel .15mm")[0]
    assert any("8x0.15" in n for n in names("8x0.15 plated")[:3])
    assert len(names("What are skus you have in nickel")) == 15
    assert len(names("Do you have a nickel")) == 15
    cat = tools.catalog_text()
    assert "## Nickel Strip Pure" in cat and "## Nickel Strip Plated" in cat
    assert "Nickel Strip Plated 1P 10x0.15 mm | Rs 480/kg | in stock" in cat


def test_prompt_has_catalog_and_company_details():
    load_real_nickel_products()
    text = brain._system(None, "kaun ho tum")[1]["text"]
    assert "www.arambhika.com" in text and "Kaun ho tum" in text
    assert "Nickel Strip Pure 2P(18650) 26x0.15 mm | Rs 4320/kg" in text
    assert "short (1-4 lines)" not in text


def test_webhook_check_flags_number_outside_token_accounts(monkeypatch):
    import httpx
    from agent import config as cfg
    cfg.set_values({"META_APP_SECRET": "testsecret"})

    def handler(req: httpx.Request):
        p = req.url.path
        if p.endswith("/debug_token"):
            return httpx.Response(200, json={"data": {"app_id": "APP", "is_valid": True, "granular_scopes": [
                {"scope": "whatsapp_business_messaging", "target_ids": ["W1"]}]}})
        if p.endswith("/APP/subscriptions"):
            return httpx.Response(200, json={"data": [{"object": "whatsapp_business_account",
                                                       "callback_url": "https://agent.example/webhook/whatsapp",
                                                       "fields": [{"name": "messages"}]}]})
        if p.endswith("/W1/phone_numbers"):
            return httpx.Response(200, json={"data": [{"id": "999", "display_phone_number": "+91 other"}]})
        if p.endswith("/W1/subscribed_apps"):
            return httpx.Response(200, json={"data": [{"whatsapp_business_api_data": {"name": "Agent", "id": "APP"}}]})
        raise AssertionError(p)
    real = httpx.AsyncClient
    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    r = asyncio.run(whatsapp.check_and_fix("https://agent.example/webhook/whatsapp", fix=True))
    assert not r["ok"] and any("not in any account" in line for line in r["lines"])


def test_webhook_check_finds_accounts_when_token_lists_none(monkeypatch):
    # Full-access system-user tokens give no target_ids; the check must still find the account and subscribe.
    import httpx
    from agent import config as cfg
    cfg.set_values({"META_APP_SECRET": "testsecret"})
    posted = []

    def handler(req: httpx.Request):
        p = req.url.path
        if p.endswith("/debug_token"):
            return httpx.Response(200, json={"data": {"app_id": "APP", "user_id": "SU", "is_valid": True,
                                                      "granular_scopes": [{"scope": "whatsapp_business_messaging"}]}})
        if p.endswith("/SU/assigned_whatsapp_business_accounts"):
            return httpx.Response(200, json={"data": [{"id": "W9", "name": "Arambhika Agent"}]})
        if p.endswith("/APP/subscriptions"):
            return httpx.Response(200, json={"data": [{"object": "whatsapp_business_account",
                                                       "callback_url": "https://agent.example/webhook/whatsapp",
                                                       "fields": [{"name": "messages"}]}]})
        if p.endswith("/W9/phone_numbers"):
            return httpx.Response(200, json={"data": [{"id": "111", "display_phone_number": "+91 5821"}]})
        if p.endswith("/W9/subscribed_apps") and req.method == "GET":
            return httpx.Response(200, json={"data": []})
        if p.endswith("/W9/subscribed_apps") and req.method == "POST":
            posted.append(p)
            return httpx.Response(200, json={"success": True})
        raise AssertionError(p)
    real = httpx.AsyncClient
    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    r = asyncio.run(whatsapp.check_and_fix("https://agent.example/webhook/whatsapp", fix=True))
    assert posted == ["/v26.0/W9/subscribed_apps"] and r["ok"] and r["fixed"]


def test_files_only_when_customer_asks(monkeypatch, claude):
    sent = setup_send(monkeypatch)
    db.set_setting("audience", "everyone")
    claude([("reply", {"messages": ["Haan ji, available hai."], "language": "hinglish", "intent": "product_info",
                       "lead_score": 30, "lead_reason": "", "needs_human": False, "customer_name": "", "summary": ""})])
    assert replies.asked_for_file("photo bhejo") and not replies.asked_for_file("nickel ke product batao")
    run(replies.handle_inbound(whatsapp.parse(payload("nickel ke product batao", "f1"))[0]))
    assert sent == ["Haan ji, available hai."]


def test_whatsapp_format_and_links():
    from agent import library
    t = replies.whatsapp_format("## Options\n- **Pure 8x0.15** - Rs 1450/kg\n1. Plated\n\n\n"
                                "[Pure strip](https://www.arambhika.com/product/x) <https://www.arambhika.com/product/y>")
    assert t == ("*Options*\n• *Pure 8x0.15* - Rs 1450/kg\n• Plated\n\nPure strip:\n"
                 "https://www.arambhika.com/product/x https://www.arambhika.com/product/y")
    db.set_setting("store_product_url", "https://www.arambhika.com/products/")
    tools.init()  # fixes the old wrong /products/ start
    assert library.product_link({"url": "nickel-strip-plated-1p-8x0-30-mm"}) == \
        "https://www.arambhika.com/product/nickel-strip-plated-1p-8x0-30-mm"
    assert library.zoho_image_url({"image_doc_id": "4027527000000116648", "image_name": "NPT4 Image.jpeg"}) == \
        "https://www.arambhika.com/zimg/4027527000000116648/NPT4%20Image.jpeg"


def test_add_question_and_answer_by_hand():
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    from agent import web
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        r = client.post("/questions/add", data={"question": "Pune delivery kitne din?", "answer": "3-4 din, ji."})
        assert r.status_code == 200 and "Teach the agent" in r.text
    assert "Pune delivery kitne din?" in brain.knowledge_text() and "3-4 din" in brain.knowledge_text()


def test_customer_notes_can_be_cleared_and_several_account_ids(monkeypatch):
    db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
    db.upsert_contact("919999900001", "Ravi")
    db.update_contact("919999900001", notes="- 20 kg nickel rate: talk to Lokesh")
    from agent import web, config as cfg
    with TestClient(web.app, base_url="https://testserver") as client:
        client.post("/login", data={"password": "abcdefghij"})
        assert "Lokesh" in client.get("/chats/919999900001").text
        client.post("/chats/919999900001/notes", data={"notes": "x", "clear": "1"})
    assert db.get_contact("919999900001")["notes"] == ""
    import httpx
    seen = []
    cfg.set_values({"META_WABA_ID": "W1, W2"})

    def handler(req):
        p = req.url.path
        seen.append(p)
        if p.endswith("/debug_token"):
            return httpx.Response(200, json={"data": {"app_id": "", "is_valid": True}})
        if p.endswith("/phone_numbers"):
            return httpx.Response(200, json={"data": [{"id": "111"}]})
        if p.endswith("/subscribed_apps"):
            return httpx.Response(200, json={"data": []})
        raise AssertionError(p)
    real = httpx.AsyncClient
    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    asyncio.run(whatsapp.check_and_fix("https://agent.example/webhook/whatsapp", fix=False))
    assert any("/W1/" in p for p in seen) and any("/W2/" in p for p in seen)
