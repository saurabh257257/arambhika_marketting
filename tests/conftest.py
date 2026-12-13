import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_ENV_FILE", str(tmp_path / "agent.env"))
    monkeypatch.setenv("AGENT_DATA_DIR", str(tmp_path / "data"))
    from agent import config, db, replies
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "agent.env")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(replies, "DEBOUNCE_SECONDS", 0)
    config._values.clear()
    config.set_values({"META_APP_SECRET": "testsecret", "WA_PHONE_NUMBER_ID": "111", "WA_ACCESS_TOKEN": "tok",
                       "ANTHROPIC_API_KEY": "sk-test"})
    config.ensure_generated()
    db.init()
    yield
