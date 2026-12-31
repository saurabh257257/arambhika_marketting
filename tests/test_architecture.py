from fastapi.testclient import TestClient

from agent import config, db, web


def test_architecture_page_shows_accounts_and_no_keys():
    db.set_setting("login_required", False)
    html = TestClient(web.app).get("/architecture").text
    for text in ("ads.arambhika.com", "saurabh257257", "info@arambhika.com", "@arambhika.official",
                 "Arambhika Enablers", "to confirm"):
        assert text in html
    for name in config.SECRET_NAMES:
        value = config.get(name)
        assert not value or len(value) < 6 or value not in html
