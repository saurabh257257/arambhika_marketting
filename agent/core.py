"""The agent loop: Claude thinks, calls our tools, and finishes by calling a 'final' tool.

Every job (WhatsApp replies, video scripts, comment replies, nightly learning) runs through
run(). It also records what each Claude call cost and stops when the monthly budget is used up.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import anthropic

from . import config, db

log = logging.getLogger("agent.core")

# US$ per million tokens: (input, output, cache read, cache write). Checked Dec 2026.
PRICES = {
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}
DEFAULT_PRICE = (5.0, 25.0, 0.50, 6.25)

ToolFn = Callable[[dict[str, Any], "Context"], Awaitable[Any]]


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Tool:
    name: str
    description: str
    schema: dict[str, Any]
    fn: ToolFn | None = None     # None for the final tool
    final: bool = False

    def spec(self) -> dict[str, Any]:
        spec = {"name": self.name, "description": self.description, "input_schema": self.schema}
        if self.final:
            spec["strict"] = True  # the final answer must match its schema exactly
        return spec


@dataclass
class Context:
    """What tools may need while a job runs, and what they leave behind."""
    task: str
    phone: str | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)   # files to send after the reply
    questions: list[int] = field(default_factory=list)                 # questions created for Saurabh
    trace: list[str] = field(default_factory=list)                     # tool calls, for the dashboard
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Result:
    final: dict[str, Any]
    ctx: Context
    usd: float
    turns: int


# ---------- cost tracking ----------

def init() -> None:
    with db.connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, task TEXT NOT NULL, model TEXT NOT NULL,
            input INTEGER, output INTEGER, cache_read INTEGER, cache_write INTEGER, usd REAL)""")


def cost(model: str, u: Any) -> float:
    p = next((v for k, v in PRICES.items() if model.startswith(k)), DEFAULT_PRICE)
    inp = getattr(u, "input_tokens", 0) or 0
    out = getattr(u, "output_tokens", 0) or 0
    cr = getattr(u, "cache_read_input_tokens", 0) or 0
    cw = getattr(u, "cache_creation_input_tokens", 0) or 0
    return (inp * p[0] + out * p[1] + cr * p[2] + cw * p[3]) / 1_000_000


def record(task: str, model: str, u: Any) -> float:
    usd = cost(model, u)
    with db.connect() as c:
        c.execute("INSERT INTO usage(ts,task,model,input,output,cache_read,cache_write,usd) VALUES(?,?,?,?,?,?,?,?)",
                  (db.iso(), task, model, getattr(u, "input_tokens", 0) or 0, getattr(u, "output_tokens", 0) or 0,
                   getattr(u, "cache_read_input_tokens", 0) or 0, getattr(u, "cache_creation_input_tokens", 0) or 0, usd))
    return usd


def month_spend() -> float:
    start = datetime.now(config.TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with db.connect() as c:
        return c.execute("SELECT COALESCE(SUM(usd),0) FROM usage WHERE ts>=?", (db.iso(start.astimezone(timezone.utc)),)).fetchone()[0]


def spend_by_task() -> list[dict[str, Any]]:
    start = datetime.now(config.TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with db.connect() as c:
        rows = c.execute("SELECT task, COUNT(*) n, SUM(usd) usd FROM usage WHERE ts>=? GROUP BY task ORDER BY usd DESC",
                         (db.iso(start.astimezone(timezone.utc)),)).fetchall()
    return [dict(r) for r in rows]


def check_budget() -> None:
    budget = float(db.get_setting("claude_monthly_budget_usd") or 0)
    if budget and month_spend() >= budget:
        raise BudgetExceeded(f"Claude budget for this month (${budget:g}) is used up. Raise it in Settings or wait for next month.")


# ---------- the loop ----------

_fallback_ok = True


_clients: dict[str, anthropic.AsyncAnthropic] = {}


def _client() -> anthropic.AsyncAnthropic:
    """One shared client per key, so calls reuse the open connection instead of a new TLS handshake each time."""
    key = config.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("Claude API key not set (Keys page)")
    if key not in _clients:
        _clients.clear()
        _clients[key] = anthropic.AsyncAnthropic(api_key=key)
    return _clients[key]


async def _create(params: dict[str, Any]) -> Any:
    """One Claude call. Tests replace this."""
    global _fallback_ok
    client = _client()
    if _fallback_ok:
        try:
            # If the model declines, the API retries on a fallback model.
            return await client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
        except anthropic.BadRequestError as e:
            # The fallback beta may not accept this request; retry once without it.
            log.warning("fallback beta refused, retrying without it: %s", e)
            resp = await client.messages.create(**params)
            _fallback_ok = False  # plain call works, so skip the beta from now on
            return resp
    return await client.messages.create(**params)


def _result_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


async def run(task: str, system: list[dict[str, Any]], messages: list[dict[str, Any]], tools: list[Tool],
              ctx: Context | None = None, *, effort: str | None = None, max_turns: int = 8,
              model: str | None = None) -> Result:
    """Run the agent until it calls the final tool. Returns that tool's input."""
    check_budget()
    s = db.all_settings()
    model = model or s["reply_model"]
    ctx = ctx or Context(task=task)
    by_name = {t.name: t for t in tools}
    final_tool = next(t for t in tools if t.final)
    msgs = list(messages)
    total = 0.0
    for turn in range(1, max_turns + 1):
        last = turn == max_turns
        params: dict[str, Any] = dict(
            model=model, max_tokens=16000, system=system, messages=msgs,
            tools=[t.spec() for t in tools], tool_choice={"type": "auto"},
            output_config={"effort": effort or s["reply_effort"]},
        )
        resp = await _create(params)
        total += record(task, model, resp.usage)
        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude declined this request")
        calls = [b for b in resp.content if b.type == "tool_use"]
        final = next((b for b in calls if b.name == final_tool.name), None)
        if final is not None:
            # Run any tools called alongside the final one (e.g. send_file), then finish.
            for b in calls:
                if b is not final and b.name in by_name and by_name[b.name].fn is not None:
                    ctx.trace.append(f"{b.name}({_result_text(b.input)[:150]})")
                    try:
                        await by_name[b.name].fn(dict(b.input), ctx)
                    except Exception as e:
                        log.warning("tool %s failed: %s", b.name, e)
            return Result(final=dict(final.input), ctx=ctx, usd=total, turns=turn)
        msgs.append({"role": "assistant", "content": resp.content})
        if not calls:
            # It answered in plain text instead of calling the final tool: ask once more.
            msgs.append({"role": "user", "content": f"Please finish by calling the {final_tool.name} tool."})
            continue
        results = []
        for b in calls:
            tool = by_name.get(b.name)
            ctx.trace.append(f"{b.name}({_result_text(b.input)[:150]})")
            try:
                if tool is None or tool.fn is None:
                    raise ValueError(f"unknown tool {b.name}")
                out = await tool.fn(dict(b.input), ctx)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": _result_text(out)})
            except Exception as e:  # tell Claude, let it carry on
                log.warning("tool %s failed: %s", b.name, e)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": f"Error: {e}", "is_error": True})
        if last:
            break
        if turn == max_turns - 1:
            results.append({"type": "text", "text": f"Last step: call {final_tool.name} now with what you have."})
        msgs.append({"role": "user", "content": results})
    raise RuntimeError(f"Agent did not finish {task} in {max_turns} steps")
