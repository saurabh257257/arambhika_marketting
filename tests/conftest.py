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
    db.set_setting("login_required", True)  # most tests check the password path; open mode has its own tests
    from agent import core, library, tools
    library.init()
    core.init()
    tools.init()
    from agent import costs, video, web
    video.init()
    costs.init()
    video._choices_cache.clear()
    web._fast_cache.clear()
    web._running.clear()
    yield


class FakeClaude:
    """Stands in for Claude: each call returns the next scripted turn.

    A turn is a list of (tool_name, input) calls, or a string for plain text.
    """

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []

    async def __call__(self, params):
        from types import SimpleNamespace
        import copy
        self.requests.append(copy.deepcopy({k: v for k, v in params.items() if k != "messages"}) | {"messages": list(params["messages"])})
        turn = self.turns.pop(0)
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_read_input_tokens=0, cache_creation_input_tokens=0)
        if isinstance(turn, str):
            return SimpleNamespace(stop_reason="end_turn", usage=usage, content=[SimpleNamespace(type="text", text=turn)])
        blocks = [SimpleNamespace(type="tool_use", id=f"tu{i}{len(self.requests)}", name=n, input=inp)
                  for i, (n, inp) in enumerate(turn)]
        return SimpleNamespace(stop_reason="tool_use", usage=usage, content=blocks)


@pytest.fixture
def claude(monkeypatch):
    from agent import core

    def install(*turns):
        fake = FakeClaude(turns)
        monkeypatch.setattr(core, "_create", fake)
        return fake
    return install
