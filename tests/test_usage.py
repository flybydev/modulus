# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""/usage: the plan limits a provider tells (the stand-in `claude` of test_claude_code.py), and the chat's own totals."""
import asyncio
import json
import re
import threading
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core.resources.agent import Agent
from modulus.core.resources.agent.subagent import AgentTool
from modulus.core.resources.provider import claude_code_provider
from modulus.core.resources.provider.claude_code_provider import ClaudeCodeProvider
from modulus.core.resources.provider.provider import PlanLimit, PlanUsage, Provider
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
from modulus.core.resources.runtime.terminal.usage import limit_lines
from tests.test_claude_code import fake_claude  # noqa: F401  (a fixture)
from tests.test_session_bus import _wait_for, make_chat
from tests.tui_helpers import _chat

# 27 December 2026, 12:00 UTC
NOW = 1798372800.0
HOUR = 3600


def answer(limits, available=True):
    """What Claude Code 2.1.352 prints for a get_usage control request."""
    return json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": "usage", "response": {
            "session": {"total_cost_usd": 0, "model_usage": {}}, "subscription_type": "max" if available else None,
            "rate_limits_available": available, "rate_limits": limits, "behaviors": None}}})


def window(percent, resets="2099-12-29T00:00:00+00:00"):
    return {"utilization": percent, "utilization_precise": None, "resets_at": resets, "locked_reason": None}


FULL = {"five_hour": window(3), "seven_day": window(58), "seven_day_opus": None, "seven_day_sonnet": None,
        "seven_day_oauth_apps": window(77), "tangelo": None, "extra_usage": {"is_enabled": False, "utilization": None},
        "model_scoped": [{"display_name": "Fable", **window(18)}]}


class Paid(Provider):
    def connect(self):
        raise AssertionError("/usage doesn't connect to a provider without a plan")


class PaidProvider(Paid):
    pass


class LocalProvider(Paid):
    self_hosted = True


def agent_of(provider, tools=None):
    llm = SimpleNamespace(provider=provider, model="m", params={}, get_model=lambda: "m")
    return SimpleNamespace(llm=llm, tools=tools or {})


def usage(*agents, chat_and_buf=None):
    chat, buf = chat_and_buf or _chat()
    chat.console.width = 80
    chat.deployment.flows = {"main": SimpleNamespace(agents={f"a{i}": a for i, a in enumerate(agents)})}
    assert chat.handle("/usage")
    return buf.getvalue()


def percents(text):
    """{limit: percent} of the limits on the screen."""
    return {name: int(p) for name, p in re.findall(r"^    (Current .+?)\n    [█░]+ +(\d+)% used", text, re.MULTILINE)}


def test_usage_shows_the_plans_limits_then_the_chats_totals(fake_claude, monkeypatch, tmp_path):  # noqa: F811
    llm, _ = fake_claude()
    monkeypatch.setenv("FAKE_CLAUDE_USAGE", answer(FULL))
    chat, buf = _chat()
    chat.spent.update(requests=2, cost=0.5, input=12_000, output=340, agents={"lead": 0.5})
    text = usage(Agent("a", llm), chat_and_buf=(chat, buf))
    assert percents(text) == {"Current session": 3, "Current week (all models)": 58, "Current week (Fable)": 18}
    assert text.count("· resets ") == 3 and "as of" not in text
    assert text.index("Claude Code") < text.index("Current session") < text.index("This chat: $0.50")
    assert "2 replies · 12.0k tokens sent, 340 written" in text and "lead" in text
    # One control request and nothing else: no prompt, so no model call
    [asked] = (tmp_path / "log.jsonl.usage").read_text().splitlines()
    assert json.loads(asked)["type"] == "control_request" and json.loads(asked)["request"]["subtype"] == "get_usage"
    assert not (tmp_path / "log.jsonl").exists()


@pytest.mark.parametrize("limits, shown", [
    ({"seven_day": window(40)}, {"Current week (all models)": 40}),
    ({"five_hour": window(None), "seven_day": window(40, resets=None)}, {"Current week (all models)": 40}),
    ({"five_hour": {"resets_at": "2099-12-29T00:00:00+00:00"}, "seven_day": window(0)}, {"Current week (all models)": 0}),
    ({"five_hour": window("12"), "seven_day": window(True), "seven_day_opus": window(-3), "seven_day_sonnet": window(9),
      "model_scoped": [None, {}, {"display_name": 4, **window(1)}, {"display_name": "Fable", **window([])}]},
     {"Current week (Sonnet)": 9}),
    ({"five_hour": window(5, resets="soon"), "seven_day": window(6, resets=17), "model_scoped": "none"},
     {"Current session": 5, "Current week (all models)": 6}),
], ids=["one window", "null fields", "no percentage", "wrong types", "unreadable reset times"])
def test_what_is_missing_or_malformed_is_left_out(fake_claude, monkeypatch, limits, shown):  # noqa: F811
    llm, _ = fake_claude()
    monkeypatch.setenv("FAKE_CLAUDE_USAGE", answer(limits))
    text = usage(Agent("a", llm))
    readable = [w for w in limits.values() if isinstance(w, dict) and str(w.get("resets_at")).startswith("2099")]
    assert percents(text) == shown and text.count("resets") <= len(readable)


@pytest.mark.parametrize("printed, line", [
    (answer(None), "gave no plan limits"),
    (answer({}), "gave no plan limits"),
    (answer([1]), "gave no plan limits"),
    ("", "stopped without telling its plan limits"),
    ("not json\n[]\n{\"type\": \"control_response\"}", "stopped without telling its plan limits"),
    (json.dumps({"type": "control_response", "response": {"subtype": "error", "request_id": "usage",
                                                          "error": "Unsupported control request subtype: get_usage"}}),
     "this version can't tell its plan limits"),
    ("hang", "no answer about its plan limits within 0.3s"),
], ids=["null", "empty", "not an object", "no output", "malformed", "too old", "too slow"])
def test_a_claude_that_cannot_tell_its_limits_gives_one_line(fake_claude, monkeypatch, printed, line):  # noqa: F811
    llm, _ = fake_claude()
    monkeypatch.setenv("FAKE_CLAUDE_USAGE", printed)
    if printed == "hang":
        monkeypatch.setattr(claude_code_provider, "USAGE_TIMEOUT", 0.3)
    text = usage(Agent("a", llm))
    [said] = [row for row in text.splitlines() if "Claude Code" in row]
    assert line in said and not percents(text) and "Nothing spent yet" in text


@pytest.mark.parametrize("auth, line", [
    ({"loggedIn": False, "authMethod": "none"}, "Claude Code: signed out, run `claude /login`"),
    ({"loggedIn": True, "authMethod": "api_key"}, "Claude Code: no plan limits for this login"),
])
def test_signed_out_and_an_api_key_login_are_told_apart(fake_claude, monkeypatch, auth, line):  # noqa: F811
    llm, _ = fake_claude()
    monkeypatch.setenv("FAKE_CLAUDE_USAGE", answer(None, available=False))
    monkeypatch.setenv("FAKE_CLAUDE_AUTH", json.dumps(auth))
    assert line in usage(Agent("a", llm)).splitlines()[0]


def test_an_api_key_in_the_environment_is_said_without_starting_claude(fake_claude, monkeypatch, tmp_path):  # noqa: F811
    llm, _ = fake_claude()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    assert "no plan limits, an API key in the environment pays" in usage(Agent("a", llm))
    assert not (tmp_path / "log.jsonl.usage").exists()


def test_a_missing_claude_is_one_line(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    text = usage(agent_of(ClaudeCodeProvider(params={"command": "no-claude"})))
    assert "Claude Code: not installed here ('no-claude' isn't on PATH)" in text and "Nothing spent yet" in text


def test_limits_that_requests_reported_stand_in_with_their_age(fake_claude, monkeypatch):  # noqa: F811
    def event(kind, used, resets=NOW + 2 * HOUR):
        return {"limit": {"status": "allowed", "rateLimitType": kind, "utilization": used, "resetsAt": resets}}
    clock = [NOW]
    monkeypatch.setattr(claude_code_provider, "time", SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic))
    monkeypatch.setattr("modulus.core.resources.runtime.terminal.usage.time",
                        SimpleNamespace(time=lambda: clock[0], localtime=time.localtime, strftime=time.strftime))
    # The newest of each kind counts; ones without a share, of an unknown kind or malformed don't
    llm, _ = fake_claude([event("five_hour", 0.2), event("five_hour", 0.35), event("seven_day", 0.58, NOW + 90 * HOUR),
                          event("seven_day_opus", None), event("overage", 0.9), {"limit": None}, {"answer": "hi"}])
    assert Agent("a", llm).message("hello") == "hi"
    clock[0] += 5 * 60
    # Another agent's provider for the same program knows them too
    text = usage(agent_of(ClaudeCodeProvider(params=llm.provider.params)))
    assert percents(text) == {"Current session": 35, "Current week (all models)": 58}
    assert text.count("as of 5m 0s ago") == 2 and "From earlier requests; asked now: stopped" in text
    # The session has started over since: its old share says nothing
    clock[0] += 3 * HOUR
    assert percents(usage(Agent("a", llm))) == {"Current week (all models)": 58}
    # An answer from Claude Code itself wins
    monkeypatch.setenv("FAKE_CLAUDE_USAGE", answer({"five_hour": window(1)}))
    text = usage(Agent("a", llm))
    assert percents(text) == {"Current session": 1} and "as of" not in text


def test_each_provider_is_shown_once_agents_that_are_tools_included(fake_claude, monkeypatch, tmp_path):  # noqa: F811
    llm, _ = fake_claude()
    monkeypatch.setenv("FAKE_CLAUDE_USAGE", answer(FULL))
    tool = AgentTool("explore", "explore")
    tool.agent = agent_of(LocalProvider())  # type: ignore[assignment]
    text = usage(Agent("a", llm), agent_of(ClaudeCodeProvider(params=llm.provider.params)),
                 agent_of(PaidProvider(), tools={"explore": tool}), agent_of(PaidProvider()))
    assert text.count("Claude Code") == 1 and len(percents(text)) == 3
    assert text.count("Paid: no plan limits, it's paid by token") == 1
    assert text.count("Local: no plan limits, it runs on your own server") == 1
    assert len((tmp_path / "log.jsonl.usage").read_text().splitlines()) == 1


def test_a_provider_that_fails_does_not_take_the_others_or_the_totals_with_it():
    class BrokenProvider(Paid):
        def plan_usage(self):
            raise KeyError("limits")
    text = usage(agent_of(BrokenProvider()), agent_of(PaidProvider()))
    assert "Broken: its plan limits couldn't be read (KeyError)" in text
    assert "Paid: no plan limits" in text and "Nothing spent yet" in text


@pytest.mark.parametrize("percent, filled", [(0, 0), (50, 10), (100, 20), (130, 20)])
def test_a_limit_fits_80_columns_at_its_longest(percent, filled):
    limit = PlanLimit("Current week (" + "long " * 30 + ")", percent, NOW + 90 * HOUR, NOW - 23 * HOUR - 59 * 60)
    name, bar = limit_lines(limit, 80, NOW)
    assert name.cell_len <= 80 and bar.cell_len <= 80 and bar.plain.count("█") == filled
    assert "resets" in bar.plain and bar.plain.endswith("as of 23h 59m ago")
    assert limit_lines(limit, 60, NOW)[1].cell_len < bar.cell_len


def test_reset_times_are_local_and_name_the_day_unless_it_is_today(monkeypatch):
    monkeypatch.setenv("TZ", "UTC-2")    # POSIX spelling of two hours ahead of UTC
    time.tzset()
    try:
        today = limit_lines(PlanLimit("s", 1, NOW + HOUR, NOW), 80, NOW)[1].plain
        later = limit_lines(PlanLimit("w", 1, NOW + 36 * HOUR, NOW), 80, NOW)[1].plain
    finally:
        monkeypatch.undo()
        time.tzset()
    assert today.endswith("resets 15:00") and later.endswith("resets Tue Dec 29 02:00")


class SlowProvider(Paid):
    """Answers when it's told to."""

    def __init__(self):
        super().__init__()
        self.asked, self.go = threading.Event(), threading.Event()

    def plan_usage(self):
        self.asked.set()
        assert self.go.wait(20)
        return PlanUsage([PlanLimit("Current session", 42, None, time.time())])


def test_usage_runs_during_a_request_without_holding_up_the_screen():
    release = threading.Event()
    provider = SlowProvider()
    chat = make_chat(responder=lambda text: (release.wait(20), "done")[1])
    chat.deployment.flows["code"].agents["lead"] = agent_of(provider)

    def shown():
        console = Console(width=80, color_system=None)
        with console.capture() as got:
            for item in chat.tasks.current.transcript:
                console.print(item)
        return got.get()

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(80, 24)) as pilot:
            app._dispatch_text("go")
            assert await _wait_for(lambda: chat.tasks.current.activity is not None)
            await pilot.press(*"/usage", "enter")
            assert await _wait_for(provider.asked.is_set)
            # The provider hasn't answered, and the keys still work
            await pilot.press(*"abc")
            assert chat._draft == "abc" and "Current session" not in shown()
            provider.go.set()
            assert await _wait_for(lambda: percents(shown()) == {"Current session": 42} and "Nothing spent yet" in shown())
            assert not release.is_set() and chat.tasks.current.activity is not None

            # From an attached viewer or `modulus send`, the output is the answer
            sent = await asyncio.to_thread(chat.deliver_attached_input, 1, "/usage")
            assert sent["queued"] is False and percents("    " + sent["output"]) == {"Current session": 42}
            assert "Nothing spent yet" in sent["output"]
            release.set()
            assert await _wait_for(lambda: chat.tasks.current.activity is None)
    try:
        asyncio.run(run())
    finally:
        release.set()
        provider.go.set()
