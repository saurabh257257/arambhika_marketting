import asyncio
import io
import json
import zipfile

from fastapi.testclient import TestClient
from PIL import Image

from agent import db, media, replies, web, whatsapp
from tests.test_learning_agent import setup_send

PHONE = "919999900001"


def run(coro):
    return asyncio.run(coro)


def wa(msg, wa_id, sender=PHONE):
    msg = {"from": sender, "id": wa_id, **msg}
    return {"entry": [{"changes": [{"value": {
        "metadata": {"phone_number_id": "111"},
        "contacts": [{"wa_id": sender, "profile": {"name": "Ravi"}}],
        "messages": [msg]}}]}]}


def reply(text, notes=""):
    return [("reply", {"messages": [text], "language": "english", "intent": "product_info", "lead_score": 50,
                       "lead_reason": "x", "needs_human": False, "customer_name": "", "summary": "s",
                       "media_notes": notes})]


def png(w=3000, h=2000):
    out = io.BytesIO()
    Image.new("RGB", (w, h), (200, 100, 50)).save(out, "PNG")
    return out.getvalue()


def fake_download(files):
    async def download(media_id):
        return files[media_id]
    return download


def test_parse_describes_every_kind():
    cases = [
        ({"type": "image", "image": {"id": "M1", "mime_type": "image/jpeg", "caption": "this one"}}, "[photo] this one"),
        ({"type": "document", "document": {"id": "M2", "mime_type": "application/pdf", "filename": "req.pdf"}},
         "[file: req.pdf]"),
        ({"type": "audio", "audio": {"id": "M3", "mime_type": "audio/ogg; codecs=opus", "voice": True}}, "[voice note]"),
        ({"type": "location", "location": {"latitude": 28.5, "longitude": 77.3, "name": "Noida"}},
         "[location] Noida https://maps.google.com/?q=28.5,77.3"),
        ({"type": "contacts", "contacts": [{"name": {"formatted_name": "Amit"}, "phones": [{"phone": "+91 98"}]}]},
         "[contact card] Amit +91 98"),
        ({"type": "unsupported", "errors": [{"code": 131051, "title": "Message type unknown",
                                             "error_data": {"details": "Message type is currently not supported."}}]},
         "[unsupported message: WhatsApp did not pass it on (Message type is currently not supported.)"),
    ]
    for i, (m, want) in enumerate(cases):
        got = whatsapp.parse(wa(m, f"p{i}"))[0]
        assert got.text.startswith(want), got.text
    voice = whatsapp.parse(wa(cases[2][0], "v"))[0]
    assert voice.media == {"id": "M3", "mime": "audio/ogg", "filename": "", "voice": True, "kind": "audio"}


def test_customer_photo_is_shown_to_agent_once_then_remembered(monkeypatch, claude):
    sent = setup_send(monkeypatch)
    monkeypatch.setattr(media, "download", fake_download({"IMG1": (png(), "image/png")}))
    fake = claude(reply("Ji, yeh 8mm nickel strip jaisa hai.", "Photo of a roll of 8 mm nickel strip"),
                  reply("Sure, 20 kg noted."))
    run(replies.handle_inbound(whatsapp.parse(wa({"type": "image", "image": {"id": "IMG1", "mime_type": "image/png",
                                                                              "caption": "rate?"}}, "i1"))[0]))
    assert sent == ["Ji, yeh 8mm nickel strip jaisa hai."]
    content = fake.requests[0]["messages"][-1]["content"]
    img = next(b for b in content if b["type"] == "image")
    assert img["source"]["media_type"] == "image/jpeg"
    small = Image.open(io.BytesIO(__import__("base64").b64decode(img["source"]["data"])))
    assert max(small.size) <= media.IMAGE_SIDE  # big phone photos are made smaller first
    assert any(b["type"] == "text" and "[photo] rate?" in b["text"] for b in content)
    first = next(m for m in db.history(PHONE) if m["direction"] == "in")
    assert json.loads(first["meta"])["seen"] == "Photo of a roll of 8 mm nickel strip"
    assert media.path_of(json.loads(first["meta"])).exists()

    run(replies.handle_inbound(whatsapp.parse(wa({"type": "text", "text": {"body": "20 kg chahiye"}}, "i2"))[0]))
    later = json.dumps(fake.requests[1]["messages"])
    assert '"image"' not in later and "Photo of a roll of 8 mm nickel strip" in later  # not paid for again


def test_pdf_goes_to_agent_as_document_and_word_file_as_text(monkeypatch, claude):
    setup_send(monkeypatch)
    docx = io.BytesIO()
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:body><w:p><w:r><w:t>Need 500 pcs 18650 holder</w:t></w:r>"
                                        "</w:p></w:body></w:document>")
    monkeypatch.setattr(media, "download", fake_download({
        "PDF1": (b"%PDF-1.4 fake", "application/pdf"), "DOC1": (docx.getvalue(), media.DOCX)}))
    fake = claude(reply("Got it."))
    a = whatsapp.parse(wa({"type": "document", "document": {"id": "PDF1", "mime_type": "application/pdf",
                                                             "filename": "BOM.pdf"}}, "d1"))[0]
    b = whatsapp.parse(wa({"type": "document", "document": {"id": "DOC1", "mime_type": media.DOCX,
                                                             "filename": "req.docx"}}, "d2"))[0]
    run(replies.handle_inbound(a))  # answered (no newer message yet in this test)
    content = fake.requests[0]["messages"][-1]["content"]
    doc = next(x for x in content if x["type"] == "document")
    assert doc["source"]["media_type"] == "application/pdf" and doc["title"] == "BOM.pdf"
    fake.turns.extend([reply("Ok.")])
    run(replies.handle_inbound(b))
    assert "Need 500 pcs 18650 holder" in json.dumps(fake.requests[1]["messages"][-1]["content"])


def test_voice_note_is_transcribed_or_team_is_told(monkeypatch, claude):
    setup_send(monkeypatch)
    monkeypatch.setattr(media, "download", fake_download({"V1": (b"OggS", "audio/ogg"), "V2": (b"OggS", "audio/ogg")}))

    async def words(path):
        return "nickel strip ka rate batao"
    monkeypatch.setattr(media, "transcribe", words)
    fake = claude(reply("Rs 120/kg."), reply("Please type it."))
    note = {"type": "audio", "audio": {"id": "V1", "mime_type": "audio/ogg; codecs=opus", "voice": True}}
    run(replies.handle_inbound(whatsapp.parse(wa(note, "a1"))[0]))
    assert "nickel strip ka rate batao" in json.dumps(fake.requests[0]["messages"][-1]["content"])
    assert "nickel strip ka rate batao" in db.history(PHONE)[0]["body"]  # also readable in the dashboard

    async def broken(path):
        raise ImportError("faster_whisper")
    monkeypatch.setattr(media, "transcribe", broken)
    note2 = {"type": "audio", "audio": {"id": "V2", "mime_type": "audio/ogg", "voice": True}}
    run(replies.handle_inbound(whatsapp.parse(wa(note2, "a2"))[0]))
    assert "could not listen to this voice note" in json.dumps(fake.requests[1]["messages"][-1]["content"])
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM notifications WHERE text LIKE '%voice note the agent could not%'"
                         ).fetchone()[0] == 1


def test_reaction_gets_no_reply_and_download_failure_is_said(monkeypatch, claude):
    sent = setup_send(monkeypatch)
    run(replies.handle_inbound(whatsapp.parse(wa({"type": "reaction", "reaction": {"message_id": "x", "emoji": "👍"}},
                                                 "r1"))[0]))
    assert sent == []

    async def fails(media_id):
        raise RuntimeError("Meta 100: bad id")
    monkeypatch.setattr(media, "download", fails)
    fake = claude(reply("Please send again."))
    run(replies.handle_inbound(whatsapp.parse(wa({"type": "image", "image": {"id": "X"}}, "r2"))[0]))
    assert "could not download" in json.dumps(fake.requests[0]["messages"][-1]["content"])


def test_dashboard_shows_media_and_keeps_it_private(monkeypatch, claude):
    setup_send(monkeypatch)
    monkeypatch.setattr(media, "download", fake_download({"IMG1": (png(40, 30), "image/png"),
                                                          "H1": (b"<script>x</script>", "text/html")}))
    claude(reply("ok", "a small orange square"), reply("ok"))
    run(replies.handle_inbound(whatsapp.parse(wa({"type": "image", "image": {"id": "IMG1"}}, "s1"))[0]))
    run(replies.handle_inbound(whatsapp.parse(wa({"type": "document", "document": {"id": "H1", "filename": "a.html"}},
                                                 "s2"))[0]))
    rows = [m for m in db.history(PHONE) if m["direction"] == "in"]
    with TestClient(web.app, base_url="https://testserver") as client:
        assert client.get(f"/media/{rows[0]['id']}", follow_redirects=False).status_code in (302, 303, 401)
        from agent import auth
        db.set_setting("password_hash", auth.hash_secret("abcdefghij"))
        client.post("/login", data={"password": "abcdefghij"})
        r = client.get(f"/media/{rows[0]['id']}")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        h = client.get(f"/media/{rows[1]['id']}")
        assert h.headers["content-disposition"].startswith("attachment")
        page = client.get(f"/chats/{PHONE}").text
        assert f'src="/media/{rows[0]["id"]}"' in page and "Agent saw: a small orange square" in page
        assert "Open a.html" in page


def test_repeated_unsupported_messages_get_one_reply_only(monkeypatch, claude):
    sent = setup_send(monkeypatch)
    claude(reply("Ji, yeh message yahan nahi khul raha. Normal photo ya text mein bhejiye."))
    bad = {"type": "unsupported", "errors": [{"code": 131051, "title": "Message type unknown"}]}
    run(replies.handle_inbound(whatsapp.parse(wa(bad, "u1"))[0]))
    run(replies.handle_inbound(whatsapp.parse(wa(bad, "u2"))[0]))
    run(replies.handle_inbound(whatsapp.parse(wa(bad, "u3"))[0]))
    assert len(sent) == 1  # asked once, then quiet
    from agent.web import _wa_html
    assert "did not pass on" in str(_wa_html("[unsupported]"))
