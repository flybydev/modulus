# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for Phase B: TaskInbox, automatic wake-ups, notify watchers, routing, and terminal lifecycle."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from modulus.core.resources.inbox import (
    MAX_PENDING_WAKEUPS,
    NoInbox,
    TaskInbox,
    current_inbox,
    is_automatic,
    require_inbox,
    with_inbox,
)

HOME_FUNCS = Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions"
if str(HOME_FUNCS) not in sys.path:
    sys.path.insert(0, str(HOME_FUNCS))


def test_require_inbox_raises_without_binding():
    assert current_inbox() is None
    with pytest.raises(NoInbox, match="no task inbox"):
        require_inbox()


def test_task_inbox_register_deliver_cancel_and_cap():
    delivered: list[str] = []
    inbox = TaskInbox(delivered.append, max_pending=3)
    cancelled: list[int] = []

    unreg1, gen1 = inbox.register(lambda: cancelled.append(1))
    unreg2, gen2 = inbox.register(lambda: cancelled.append(2))
    _unreg3, _gen3 = inbox.register(lambda: cancelled.append(3))
    assert inbox.pending_count == 3

    with pytest.raises(ValueError, match="too many pending wake-ups"):
        inbox.register(lambda: None)

    assert inbox.deliver("[automatic] first", generation=gen1) is True
    unreg1()
    assert inbox.pending_count == 2
    assert delivered == ["[automatic] first"]

    # cancel_all invokes remaining cancel hooks and bumps generation so late deliveries are dropped
    count = inbox.cancel_all()
    assert count == 2
    assert set(cancelled) == {2, 3}
    assert inbox.deliver("[automatic] stale", generation=gen2) is False
    assert delivered == ["[automatic] first"]
    unreg2()

    # close=True prevents future registrations and deliveries
    inbox.cancel_all(close=True)
    with pytest.raises(ValueError, match="closed"):
        inbox.register(lambda: None)
    assert inbox.deliver("[automatic] after close") is False


def test_is_automatic():
    assert is_automatic("[automatic] wake-up: check build") is True
    assert is_automatic("  [automatic] background p1 exited 0") is True
    assert is_automatic("hello") is False


def test_route_rules_sends_automatic_to_lead():
    from code_tools.git_flow import route_rules

    res = json.loads(route_rules("[automatic] wake-up: check CI"))
    assert res["route"] == "task"


def test_schedule_wakeup_requires_inbox():
    from code_tools.shell import schedule_wakeup

    with pytest.raises(NoInbox):
        schedule_wakeup(1.0, "check status")


def test_schedule_wakeup_delivers_and_cancels():
    from code_tools.shell import schedule_wakeup

    got: list[str] = []
    done = threading.Event()

    def _deliver(msg: str) -> None:
        got.append(msg)
        done.set()

    inbox = TaskInbox(_deliver)
    with with_inbox(inbox):
        out = schedule_wakeup(0.05, "check server")
    assert "Scheduled wake-up" in out
    assert done.wait(timeout=2.0)
    assert got == ["[automatic] wake-up: check server"]
    assert inbox.pending_count == 0

    # Cancelled before firing -> never delivered
    got2: list[str] = []
    inbox2 = TaskInbox(got2.append)
    with with_inbox(inbox2):
        schedule_wakeup(0.2, "should be cancelled")
    assert inbox2.pending_count == 1
    inbox2.cancel_all()
    time.sleep(0.3)
    assert got2 == []


def test_schedule_wakeup_respects_20_cap():
    from code_tools.shell import schedule_wakeup

    inbox = TaskInbox(lambda _m: None)
    try:
        with with_inbox(inbox):
            for i in range(MAX_PENDING_WAKEUPS):
                schedule_wakeup(60.0, f"note {i}")
            with pytest.raises(ValueError, match="too many pending wake-ups"):
                schedule_wakeup(60.0, "one too many")
    finally:
        inbox.cancel_all(close=True)


def test_run_command_notify_validation_and_delivery(tmp_path, monkeypatch):
    from tests.tool_parts import shell

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setattr(shell, "_approve", lambda _cmd: None)

    with pytest.raises(ValueError, match="requires background=true"):
        shell.run_command("echo hi", background=False, notify=True)

    with pytest.raises(NoInbox):
        shell.run_command("echo hi", background=True, notify=True)

    got: list[str] = []
    done = threading.Event()

    def _deliver(msg: str) -> None:
        got.append(msg)
        done.set()

    inbox = TaskInbox(_deliver)
    try:
        with with_inbox(inbox):
            out = shell.run_command("echo hello-notify", background=True, notify=True)
        assert "Will notify this task automatically" in out
        assert done.wait(timeout=3.0)
        assert len(got) == 1
        assert got[0].startswith("[automatic] background ")
        assert "exited 0; last 30 lines:" in got[0]
        assert "hello-notify" in got[0]
    finally:
        shell.stop_all()
        inbox.cancel_all(close=True)


def test_terminal_lifecycle_and_question_safety():
    from modulus.core.resources.runtime.terminal.task import TaskManager
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp

    # Transcript formatting distinguishes automatic vs user messages
    auto_render = ModulusTerminalApp._format_queued_transcript("[automatic] wake-up: ping")
    user_render = ModulusTerminalApp._format_queued_transcript("hello user")
    assert auto_render.plain.startswith("auto> ")
    assert user_render.plain.startswith("> ")
    assert auto_render.style != user_render.style

    # TaskManager.dismiss cancels and closes the task's inbox
    tm = TaskManager("s1")
    tm.new("first")
    t2 = tm.new("second")
    cancelled: list[bool] = []
    t2.inbox = TaskInbox(lambda _m: None)
    t2.inbox.register(lambda: cancelled.append(True))
    assert tm.dismiss(t2.id) is True
    assert cancelled == [True]
    assert t2.inbox.deliver("[automatic] late") is False


def test_inbox_deliver_waits_when_question_open():
    from modulus.core.resources.runtime.terminal.sent import SentMessages
    from modulus.core.resources.runtime.terminal.task import TaskManager
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp

    class _FakeChat:
        def __init__(self) -> None:
            self.tasks = TaskManager("s1")
            self.tasks.new("first")
            self._input_lock = threading.RLock()
            self._on_inbox_deliver = None
            self._pastes = type("_P", (), {"expand": staticmethod(lambda s: s)})()
            self.console = type("_C", (), {"print": staticmethod(lambda *a, **k: None)})()
            self.show_thinking = False
            self.reports = []
            self._textual_app = None
            self._outcomes_over = False
            self.sent = SentMessages(self)

    chat = _FakeChat()
    app = object.__new__(ModulusTerminalApp)
    app.chat = chat
    app._user_quit = False
    app._busy_tasks = set()
    dispatched: list[str] = []
    app._dispatch_text = lambda text, task=None: dispatched.append(text)
    app.post_message = lambda _m: None

    task = chat.tasks.current
    task.questions.append({"question": "Allow?", "choices": ["yes", "no"]})
    task.queued.append("[automatic] wake-up: do not answer question")

    # With a question open, _on_inbox_deliver must NOT dispatch or consume the queued message
    app._on_inbox_deliver(task)
    assert dispatched == []
    assert list(task.queued) == ["[automatic] wake-up: do not answer question"]

    # Once the question is cleared, _on_inbox_deliver dispatches it
    task.questions.clear()
    app._on_inbox_deliver(task)
    assert dispatched == ["[automatic] wake-up: do not answer question"]
    assert list(task.queued) == []


def test_start_task_requires_spawner_and_routes_to_lead():
    from code_tools.git_flow import route_rules
    from code_tools.shell import start_task

    from modulus.core.resources.inbox import NoTaskSpawner, with_spawner

    with pytest.raises(NoTaskSpawner, match="no task spawner"):
        start_task("watch the build", title="CI")

    calls: list[tuple[str, str]] = []

    def _spawn(prompt: str, title: str) -> int:
        calls.append((prompt, title))
        return 7

    with with_spawner(_spawn):
        res = start_task("watch the build", title="CI")
    assert res == "Started task #7"
    assert calls == [("watch the build", "CI")]

    routed = json.loads(route_rules("[agent-started from task #1] watch the build"))
    assert routed["route"] == "task"


def test_inbox_auto_turn_and_cost_limits():
    inbox = TaskInbox(lambda _m: None, max_turns_per_hour=2, max_auto_cost=1.5)
    assert inbox.check_auto_limit() is None

    inbox.record_auto_turn(cost=0.4)
    assert inbox.check_auto_limit() is None
    inbox.record_auto_turn(cost=0.4)
    reason = inbox.check_auto_limit()
    assert reason is not None and "2 per hour reached" in reason
    assert inbox.mark_paused_notified() is True
    assert inbox.mark_paused_notified() is False

    # Cost cap independent of turn cap
    inbox_cost = TaskInbox(lambda _m: None, max_turns_per_hour=30, max_auto_cost=1.5)
    inbox_cost.record_auto_turn(cost=1.6)
    reason2 = inbox_cost.check_auto_limit()
    assert reason2 is not None and "$1.5 automatic cost cap reached" in reason2


def test_start_agent_task_marks_message_keeps_focus_and_enforces_cap(monkeypatch):
    from rich.console import Console

    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.runtime.terminal.task import TaskManager

    chat = object.__new__(TerminalChat)
    chat.tasks = TaskManager("s1")
    chat.tasks.new("main")
    chat._input_lock = threading.RLock()
    chat._in_legacy_loop = False
    chat._on_inbox_deliver = lambda _t: None
    chat._textual_app = None
    chat.reports = None
    chat.console = Console(record=True, width=100)
    chat.source = type(
        "_S",
        (),
        {"deployment": type("_D", (), {"project": type("_P", (), {"vars": {"MAX_AGENT_TASKS": "2"}})()})()},
    )()

    started_prompts: list[tuple[int, str]] = []
    started_ev = threading.Event()
    release_ev = threading.Event()

    def _fake_run_request(task, text: str):
        started_prompts.append((task.id, text))
        started_ev.set()
        release_ev.wait(timeout=3.0)
        with chat._input_lock:
            task.status = "done"

    chat.run_request = _fake_run_request

    try:
        tid1 = chat.start_agent_task("monitor CI", title="CI watch", parent_task_id=1)
        assert tid1 == 2
        # Does not steal focus from task 1
        assert chat.tasks.focused == 1
        t2 = chat.tasks.tasks[tid1]
        assert t2.started_by_task == 1
        assert t2.title == "CI watch"
        assert started_ev.wait(timeout=2.0)
        assert started_prompts[0][0] == 2
        assert started_prompts[0][1].startswith("[agent-started from task #1]")
        assert "monitor CI" in started_prompts[0][1]

        tid2 = chat.start_agent_task("monitor server", title="Server", parent_task_id=1)
        assert tid2 == 3

        # Third concurrent agent-started task hits MAX_AGENT_TASKS=2
        with pytest.raises(ValueError, match="too many agent-started tasks running"):
            chat.start_agent_task("monitor logs", title="Logs", parent_task_id=1)
    finally:
        release_ev.set()
        for t in list(chat.tasks.tasks.values()):
            if t.thread is not None:
                t.thread.join(timeout=2.0)


def test_watchers_command_lists_and_stops():
    from rich.console import Console

    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.runtime.terminal.task import TaskManager

    chat = object.__new__(TerminalChat)
    chat.tasks = TaskManager("s1")
    t1 = chat.tasks.new("main")
    t2 = chat.tasks.new("CI watch")
    t2.started_by_task = 1
    t2.status = "running"
    chat._input_lock = threading.RLock()
    chat._in_legacy_loop = False
    chat._on_inbox_deliver = lambda _t: None
    chat._textual_app = None
    chat.console = Console(record=True, width=120)
    chat.source = type(
        "_S",
        (),
        {"deployment": type("_D", (), {"project": type("_P", (), {"vars": {}})()})()},
    )()

    cancelled: list[str] = []
    inbox = chat._ensure_task_inbox(t1)
    inbox.register(lambda: cancelled.append("notify"), kind="notify", label="pytest -q")
    inbox.register(
        lambda: cancelled.append("wakeup"),
        kind="wakeup",
        label="check deploy",
        fire_at=time.monotonic() + 120.0,
    )

    watchers = inbox.list_watchers()
    w_notify = watchers[0]["id"]
    w_wakeup = watchers[1]["id"]

    chat.watchers_command("")
    out = chat.console.export_text()
    assert w_notify in out and "notify" in out and "pytest -q" in out
    assert w_wakeup in out and "wakeup" in out and "check deploy" in out
    assert "Task #2" in out and "CI watch" in out

    # Stop one watcher by id
    chat.watchers_command(f"stop {w_notify}")
    assert cancelled == ["notify"]
    assert len(inbox.list_watchers()) == 1

    # Stop all cancels remaining watchers and stops running agent-started tasks
    chat.watchers_command("stop all")
    assert set(cancelled) == {"notify", "wakeup"}
    assert len(inbox.list_watchers()) == 0
    assert t2.status == "stopped"


def test_auto_limits_reads_deployment_vars():
    from modulus.core.models.deployment import DeploymentConfig
    from modulus.core.models.vars import VarsConfig
    from modulus.core.resources.deployment import Deployment
    from modulus.core.resources.runtime.terminal.chat import TerminalChat

    dep = Deployment(
        DeploymentConfig(name="d"),
        {},
        {},
        vars={"AUTO_MAX_TURNS_PER_HOUR": "12", "AUTO_MAX_COST": "0.75", "MAX_AGENT_TASKS": "2"},
    )
    chat = object.__new__(TerminalChat)
    chat.source = type("_S", (), {"deployment": dep})()
    assert chat._auto_limits() == (12, 0.75, 2)

    # Also supports fallback to deployment.project.vars as VarsConfig
    dep2 = type("_D", (), {"project": type("_P", (), {"vars": VarsConfig(values={"AUTO_MAX_COST": "1.25"})})()})()
    chat.source = type("_S", (), {"deployment": dep2})()
    turns, cost, tasks = chat._auto_limits()
    assert turns == 0 and cost == 1.25 and tasks == 4


def _flow_chat(llm, vars=None):
    """A chat on a real deployment, whose flow runs one agent with this model and a `look` tool."""
    import io
    from types import SimpleNamespace

    from rich.console import Console

    from modulus.core.parser import TomlParser
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.deployment import Deployment
    from modulus.core.resources.flow import Flow
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.tool import Function

    parser = TomlParser()
    agent = Agent("a", llm, tools={"look": Function("look", lambda page: f"page {page}", "look")}, max_iter=50)
    flows = {"f": Flow(parser.parse_flow_text("f", '[node.a]\nagent = "a"'), {"a": agent})}
    config = parser.parse_deployment_text("d", '[terminal.t]\ninput = "f"\n[flow.f]\ninput = "t"')
    return TerminalChat(SimpleNamespace(deployment=Deployment(config, flows, vars=vars)), "t",
                        console=Console(file=io.StringIO(), width=100, color_system=None))


def _wake(chat, times):
    """Wake the chat's task this many times, and run each wake-up that gets through, as the chat's app does."""
    task = chat.tasks.current
    inbox = chat._ensure_task_inbox(task)

    def work():
        for i in range(times):
            inbox.deliver(f"[automatic] wake-up: {i}")
            while task.queued:
                chat.run_request(task, task.queued.popleft())
    # Not on the main thread: that's the plain loop's path, which has no automatic turns
    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout=30.0)
    assert not thread.is_alive()
    return inbox


def test_many_automatic_turns_in_an_hour_are_not_paused_by_default(monkeypatch):
    from tests.fakes import ScriptedLLM

    monkeypatch.delenv("AUTO_MAX_TURNS_PER_HOUR", raising=False)
    llm = ScriptedLLM()
    inbox = _wake(_flow_chat(llm), 45)
    assert len(llm.messages) == 45
    assert inbox.check_auto_limit() is None


@pytest.mark.parametrize("vars, env", [({"AUTO_MAX_TURNS_PER_HOUR": 3}, None), ({"AUTO_MAX_TURNS_PER_HOUR": "3"}, None),
                                       ({}, "3")])
def test_an_hourly_limit_that_is_set_pauses_automatic_turns(monkeypatch, vars, env):
    from tests.fakes import ScriptedLLM

    monkeypatch.delenv("AUTO_MAX_TURNS_PER_HOUR", raising=False)
    if env is not None:
        monkeypatch.setenv("AUTO_MAX_TURNS_PER_HOUR", env)
    llm = ScriptedLLM()
    chat = _flow_chat(llm, vars)
    inbox = _wake(chat, 6)
    assert len(llm.messages) == 3
    assert inbox.check_auto_limit() == "3 per hour reached"
    assert "automatic wake-ups paused: 3 per hour reached" in "\n".join(map(str, chat.tasks.current.transcript))
    # An hour later they go on
    assert inbox.check_auto_limit(now=time.monotonic() + 3601) is None


def _thirty_cents_a_call(*replies):
    from tests.test_cost import PricedLLM

    llm = PricedLLM(*replies)
    llm.price = {"input": 0.3, "output": 0.0}
    return llm


def test_the_default_cost_cap_stops_repeated_automatic_turns_on_a_priced_model(monkeypatch):
    for name in ("AUTO_MAX_TURNS_PER_HOUR", "AUTO_MAX_COST"):
        monkeypatch.delenv(name, raising=False)
    llm = _thirty_cents_a_call()
    inbox = _wake(_flow_chat(llm), 20)
    assert len(llm.messages) == 7       # the seventh turn takes it from $1.80 to $2.10
    assert inbox.auto_cost == pytest.approx(2.1)
    assert inbox.check_auto_limit() == "$2 automatic cost cap reached"


def test_the_default_cost_cap_stops_one_long_automatic_turn_on_a_priced_model(monkeypatch):
    from tests.fakes import tool_call

    monkeypatch.delenv("AUTO_MAX_COST", raising=False)
    llm = _thirty_cents_a_call(*(tool_call("look", page=str(i)) for i in range(20)))
    inbox = _wake(_flow_chat(llm), 1)
    assert len(llm.messages) == 8       # seven calls go over $2, and one more wraps up
    assert inbox.check_auto_limit() == "$2 automatic cost cap reached"


def test_within_turn_auto_cost_cap_stops_overspending():
    from modulus.core.models.deployment import DeploymentConfig
    from modulus.core.resources.agent import Agent, Budget
    from modulus.core.resources.deployment import Deployment
    from modulus.core.resources.llm.messages import LLMResponse, ToolCall
    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.tool import Function
    from tests.fakes import ScriptedLLM

    class Pinging(ScriptedLLM):
        """Goes on calling its tool until it's told that tools are switched off."""
        price = {"input": 1.0, "output": 0.0}

        def chat(self, messages, *args, **kwargs):
            response = super().chat(messages, *args, **kwargs)
            if "tools are switched off" in str(messages[-1].content):
                return LLMResponse(text="wrapped up", stop_reason="end_turn", input_tokens=100, output_tokens=0)
            return response

    # 100k input tokens at $1 a million: the first call costs $0.10, over the $0.05 cap
    llm = Pinging(*(
        LLMResponse(
            text="",
            tool_calls=[ToolCall(id=call, name="ping", arguments={})],
            stop_reason="tool_use",
            input_tokens=100_000,
            output_tokens=0,
        ) for call in ("c1", "c2", "c3")))

    pings: list[int] = []

    def _ping() -> str:
        pings.append(1)
        return "pong"

    agent = Agent(
        name="a",
        llm=llm,
        tools={"ping": Function("ping", _ping, "ping")},
    )

    # Minimal deployment whose push runs the agent with event.max_cost
    seen_max_costs: list[float | None] = []

    class _Dep(Deployment):
        def __init__(self) -> None:
            super().__init__(DeploymentConfig(name="d"), {}, {}, vars={"AUTO_MAX_COST": "0.05"})

        def push(self, node_id, value, session_id, on_event=None, event=None):
            seen_max_costs.append(event.max_cost)
            # As a flow does: the agent makes its own budget for each request, under this one
            agent.parent_budget = Budget(event.max_cost)
            out = agent.message(value, session_id=session_id)
            event.response = out

    import io

    from rich.console import Console

    dep = _Dep()
    chat = TerminalChat(
        type("_S", (), {"deployment": dep})(),
        "t",
        console=Console(file=io.StringIO(), force_terminal=False),
        session_id="s1",
    )
    chat.tasks.new("first")
    chat.show_thinking = False
    chat.session_limit = 100.0  # Person's /budget is generous ($100)
    chat.request_limit = 100.0

    task = chat.tasks.current
    t = threading.Thread(target=chat.run_request, args=(task, "[automatic] wake-up: check"))
    t.start()
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert seen_max_costs == [0.05]
    # Stopped after the 1st call overspent $0.05 (1 wrap-up call without tools, never ran c2)
    assert len(pings) == 1
    assert len(llm.messages) == 2
    assert task.result == "wrapped up"


def test_task_runner_queued_message_formatting():
    from rich.console import Console

    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.runtime.terminal.sent import SentMessages
    from modulus.core.resources.runtime.terminal.task import TaskManager

    chat = object.__new__(TerminalChat)
    dep = type("_D", (), {"name": "d", "vars": {}})()
    chat.source = type("_S", (), {"deployment": dep})()
    chat.tasks = TaskManager("s1")
    chat.session_id = "s1"
    chat._save_session_tasks = lambda *a, **k: None
    chat._input_lock = threading.RLock()
    chat._on_inbox_deliver = lambda _t: None
    chat._in_legacy_loop = False
    chat._textual_app = None
    chat.console = Console(record=True, width=120)
    chat.show_thinking = False
    chat.reports = False
    chat._pastes = type("_P", (), {"expand": staticmethod(lambda s: s)})()
    chat.sent = SentMessages(chat)

    done = threading.Event()

    def _fake_run(task, text):
        if text.startswith("[agent-started"):
            with chat._input_lock:
                task.queued.append("follow up from user")
                task.queued.append("[automatic] wake-up: tick")

    def _fake_handle(text, task=None):
        if text == "[automatic] wake-up: tick":
            done.set()
        return True

    chat.run_request = _fake_run
    chat.handle = _fake_handle
    tid = chat.start_agent_task("watch ci", title="CI", parent_task_id=1)
    assert done.wait(timeout=3.0)
    task = chat.tasks.tasks[tid]
    rendered = [getattr(item, "plain", str(item)) for item in task.transcript]
    assert any(line.startswith("> follow up from user") for line in rendered)
    assert any(line.startswith("auto> [automatic] wake-up: tick") for line in rendered)


# ---------------------------------------------------------------------------
# Phase E: wake on output (run_command notify_on / notify_cooldown)
# ---------------------------------------------------------------------------


def test_notify_on_validation_errors(tmp_path, monkeypatch):
    from tests.tool_parts import shell as shell_mod

    monkeypatch.setenv("CODE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(shell_mod, "_approved", {"python3 -c"})
    delivered: list[str] = []
    inbox = TaskInbox(delivered.append)

    with pytest.raises(ValueError, match="background=true"):
        shell_mod.run_command("python3 -c 'print(1)'", background=False, notify_on="1")

    with pytest.raises(ValueError, match="notify_cooldown"):
        shell_mod.run_command("python3 -c 'print(1)'", background=True, notify_on="1", notify_cooldown=-1.0)

    with with_inbox(inbox):
        before = len(shell_mod._processes)
        with pytest.raises(ValueError, match="invalid notify_on regex"):
            shell_mod.run_command("python3 -c 'print(1)'", background=True, notify_on="[unclosed")
        assert len(shell_mod._processes) == before

    with pytest.raises(NoInbox):
        shell_mod.run_command("python3 -c 'print(1)'", background=True, notify_on="READY")


def test_notify_on_wakes_while_running_ignores_non_matching_and_stop_ends_it(tmp_path, monkeypatch):
    from tests.tool_parts import shell as shell_mod

    monkeypatch.setenv("CODE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(shell_mod, "_approved", {f"{Path(sys.executable).name} -c"})
    delivered: list[str] = []
    woke = threading.Event()

    def _deliver(msg: str) -> None:
        delivered.append(msg)
        woke.set()

    inbox = TaskInbox(_deliver)
    script = (
        "import sys, time; "
        "print('booting', flush=True); "
        "time.sleep(0.05); "
        "print('SERVER READY on 8080', flush=True); "
        "time.sleep(30)"
    )
    cmd = f'{sys.executable} -c "{script}"'

    with with_inbox(inbox):
        out = shell_mod.run_command(cmd, background=True, notify_on="READY", notify_cooldown=0.2)
    pid = out.splitlines()[0].split()[1]
    try:
        assert woke.wait(timeout=3.0)
        assert len(delivered) == 1
        assert delivered[0].startswith("[automatic]")
        assert "SERVER READY on 8080" in delivered[0]
        assert "booting" in delivered[0]  # context line included
        # Process is still running
        assert shell_mod._processes[pid]["process"].poll() is None

        # /watchers lists the pattern and match count
        watchers = inbox.list_watchers()
        assert len(watchers) == 1
        assert watchers[0]["kind"] == "notify_on"
        assert "/READY/" in watchers[0]["label"]
        assert "1 match" in watchers[0]["label"]

        # stop_process stops the process and unregisters the watcher
        shell_mod.stop_process(pid)
        deadline = time.monotonic() + 2.0
        while inbox.list_watchers() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert inbox.list_watchers() == []
    finally:
        shell_mod.stop_all()


def test_notify_on_cooldown_batches_matches_with_context(tmp_path, monkeypatch):
    from tests.tool_parts import shell as shell_mod

    monkeypatch.setenv("CODE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(shell_mod, "_approved", {f"{Path(sys.executable).name} -c"})
    delivered: list[str] = []
    second_delivery = threading.Event()

    def _deliver(msg: str) -> None:
        delivered.append(msg)
        if len(delivered) >= 2:
            second_delivery.set()

    inbox = TaskInbox(_deliver)
    script = (
        "import time; "
        "print('ctx-before-1', flush=True); "
        "print('ERR first', flush=True); "
        "time.sleep(0.05); "
        "print('ctx-mid', flush=True); "
        "print('ERR second', flush=True); "
        "print('ERR third', flush=True); "
        "print('ctx-after', flush=True); "
        "time.sleep(1.0)"
    )
    cmd = f'{sys.executable} -c "{script}"'

    with with_inbox(inbox):
        shell_mod.run_command(cmd, background=True, notify_on=r"ERR \w+", notify_cooldown=0.3)
    try:
        assert second_delivery.wait(timeout=4.0)
        assert len(delivered) == 2
        assert "ERR first" in delivered[0]
        assert "(1 match)" in delivered[0]
        assert "(2 matches)" in delivered[1]
        assert "ERR second" in delivered[1]
        assert "ERR third" in delivered[1]
        assert "ctx-after" in delivered[1]
    finally:
        shell_mod.stop_all()


def test_notify_and_notify_on_both_work(tmp_path, monkeypatch):
    from tests.tool_parts import shell as shell_mod

    monkeypatch.setenv("CODE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(shell_mod, "_approved", {f"{Path(sys.executable).name} -c"})
    delivered: list[str] = []
    both_done = threading.Event()

    def _deliver(msg: str) -> None:
        delivered.append(msg)
        if len(delivered) >= 2:
            both_done.set()

    inbox = TaskInbox(_deliver)
    script = "print('ignorable', flush=True); print('PASS suite', flush=True)"
    cmd = f'{sys.executable} -c "{script}"'

    with with_inbox(inbox):
        shell_mod.run_command(cmd, background=True, notify=True, notify_on="PASS", notify_cooldown=0.1)
    try:
        assert both_done.wait(timeout=3.0)
        assert any("matched /PASS/" in m and "PASS suite" in m for m in delivered)
        assert any("exited 0" in m for m in delivered)
        deadline = time.monotonic() + 2.0
        while inbox.list_watchers() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert inbox.list_watchers() == []
    finally:
        shell_mod.stop_all()


def test_notify_on_cancelled_with_task_inbox(tmp_path, monkeypatch):
    from tests.tool_parts import shell as shell_mod

    monkeypatch.setenv("CODE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(shell_mod, "_approved", {f"{Path(sys.executable).name} -c"})
    delivered: list[str] = []
    inbox = TaskInbox(delivered.append)
    script = "import time; time.sleep(1.0); print('ALERT late', flush=True)"
    cmd = f'{sys.executable} -c "{script}"'

    with with_inbox(inbox):
        shell_mod.run_command(cmd, background=True, notify_on="ALERT", notify_cooldown=0.1)
    try:
        assert len(inbox.list_watchers()) == 1
        assert inbox.cancel_all() == 1
        assert inbox.list_watchers() == []
        time.sleep(0.4)
        assert delivered == []
    finally:
        shell_mod.stop_all()


def test_background_process_ids_are_monotonic(tmp_path, monkeypatch):
    """Stopping an earlier background process must not cause the next ID to collide with a running one."""
    from tests.tool_parts import shell as shell_mod

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(shell_mod, "_approved", {"python3 -c"})
    monkeypatch.setattr(shell_mod, "_process_seq", 0)
    try:
        out1 = shell_mod.run_command("python3 -c 'import time; time.sleep(5)'", background=True)
        out2 = shell_mod.run_command("python3 -c 'import time; time.sleep(5)'", background=True)
        assert out1.startswith("Started p1 ")
        assert out2.startswith("Started p2 ")
        shell_mod.stop_process("p1")
        out3 = shell_mod.run_command("python3 -c 'import time; time.sleep(5)'", background=True)
        assert out3.startswith("Started p3 ")
        assert "p2" in shell_mod._processes
        assert "p3" in shell_mod._processes
    finally:
        shell_mod.stop_all()


# ---------------------------------------------------------------------------
# Phase I: Watchers survive a restart & recurring timers
# ---------------------------------------------------------------------------


def _make_persistent_chat(tmp_path, monkeypatch, session_id: str, delivered: list[tuple[int, str]]):
    from rich.console import Console

    from modulus.core.resources.runtime.terminal.chat import TerminalChat
    from modulus.core.resources.runtime.terminal.sent import SentMessages
    from modulus.core.resources.runtime.terminal.task import TaskManager

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.delenv("MODULUS_TUI_LEGACY", raising=False)
    chat = object.__new__(TerminalChat)
    chat.session_id = session_id
    chat.tasks = TaskManager(session_id)
    chat.tasks.new("")
    chat._input_lock = threading.RLock()
    chat._in_legacy_loop = False
    chat._textual_app = None
    chat._resumed = False
    chat.sent = SentMessages(chat)
    chat.console = Console(record=True, width=120)
    dep = type("_D", (), {"name": "code", "project": type("_P", (), {"vars": {}})()})()
    chat.source = type("_S", (), {"deployment": dep})()
    chat._on_inbox_deliver = lambda task: delivered.extend((task.id, m) for m in iter(lambda: task.queued.popleft() if task.queued else None, None))
    return chat


def test_pending_timer_survives_restart_and_shows_restored_in_watchers(tmp_path, monkeypatch):
    """Quit with a pending timer + auto counters, --continue, /watchers marks it restored, and it fires."""
    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp

    delivered_before: list[tuple[int, str]] = []
    chat1 = _make_persistent_chat(tmp_path, monkeypatch, "sess-timer", delivered_before)
    task1 = chat1.tasks.tasks[1]
    inbox1 = chat1._ensure_task_inbox(task1)
    inbox1.schedule_wakeup(0.35, "check staging build")
    inbox1.record_auto_turn(cost=0.12)
    inbox1.record_auto_turn(cost=0.08)

    # Simulate the real Textual quit sequence where _cancel_all_inboxes() is called
    # twice (_begin_quit + on_unmount): the second call must NOT wipe persisted watchers.
    fake_app = object.__new__(ModulusTerminalApp)
    fake_app.chat = chat1
    fake_app._cancel_all_inboxes()
    fake_app._cancel_all_inboxes()
    assert delivered_before == []

    # Continue in a fresh TerminalChat with the same session_id
    delivered_after: list[tuple[int, str]] = []
    chat2 = _make_persistent_chat(tmp_path, monkeypatch, "sess-timer", delivered_after)
    chat2._restore_tasks()

    # Automatic-work counters survived the restart
    restored_inbox = chat2.tasks.tasks[1].inbox
    assert restored_inbox is not None
    state = restored_inbox.export_state()
    assert len(state["auto_turn_times"]) == 2
    assert state["auto_cost"] == pytest.approx(0.20, abs=1e-4)

    # /watchers shows the restored marker before it fires
    chat2.watchers_command("")
    out = chat2.console.export_text()
    assert "restored" in out
    assert "check staging build" in out

    # Wait for the re-armed timer to fire
    deadline = time.monotonic() + 2.0
    while not delivered_after and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(delivered_after) == 1
    assert delivered_after[0][0] == 1
    assert "check staging build" in delivered_after[0][1]
    assert "overdue" not in delivered_after[0][1]


def test_a_session_an_older_version_paused_at_30_an_hour_is_not_paused_when_resumed(tmp_path, monkeypatch):
    from modulus.core.sessions import record_session

    monkeypatch.delenv("AUTO_MAX_TURNS_PER_HOUR", raising=False)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    now = time.time()
    record_session("code", str(tmp_path), "sess-paused", tasks=[{
        "id": 1, "title": "", "session_id": "sess-paused",
        "auto_limits": {"turn_times": [now - 60 * i for i in range(30)], "cost": 0.5}}])

    delivered: list[tuple[int, str]] = []
    chat = _make_persistent_chat(tmp_path, monkeypatch, "sess-paused", delivered)
    chat._restore_tasks()
    inbox = chat.tasks.tasks[1].inbox
    assert len(inbox.export_state()["auto_turn_times"]) == 30 and inbox.auto_cost == 0.5     # they were restored
    inbox.deliver("[automatic] go on")
    assert delivered == [(1, "[automatic] go on")]


def test_overdue_timer_fires_once_on_startup_with_overdue_note(tmp_path, monkeypatch):
    """A timer that came due while modulus was closed fires once on startup with the overdue notice."""
    from modulus.core.sessions import record_session

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    past_due = time.time() - 180.0  # 3 minutes ago
    record_session(
        "code",
        str(tmp_path),
        "sess-overdue",
        tasks=[
            {
                "id": 1,
                "title": "",
                "session_id": "sess-overdue",
                "watchers": [
                    {
                        "kind": "wakeup",
                        "note": "poll CI status",
                        "due_at": past_due,
                        "every": 0.0,
                    }
                ],
            }
        ],
    )

    delivered: list[tuple[int, str]] = []
    chat = _make_persistent_chat(tmp_path, monkeypatch, "sess-overdue", delivered)
    chat._restore_tasks()

    assert len(delivered) == 1
    tid, msg = delivered[0]
    assert tid == 1
    assert "poll CI status" in msg
    assert "(overdue by 3m, modulus was closed)" in msg
    # One-shot overdue timer should not remain armed
    assert chat.tasks.tasks[1].inbox.list_watchers() == []


def test_lost_notify_watcher_delivers_single_notice_on_restart(tmp_path, monkeypatch):
    """A background notify watcher that was running when modulus quit delivers one notice on continue."""
    from modulus.core.sessions import record_session

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    record_session(
        "code",
        str(tmp_path),
        "sess-notify",
        tasks=[
            {
                "id": 1,
                "title": "",
                "session_id": "sess-notify",
                "watchers": [
                    {
                        "kind": "notify",
                        "pid": "p3",
                        "command": "pytest -q",
                    },
                    {
                        "kind": "notify_on",
                        "pid": "p3",
                        "command": "pytest -q",
                        "pattern": "FAILED",
                        "cooldown": 30.0,
                    },
                ],
            }
        ],
    )

    delivered: list[tuple[int, str]] = []
    chat = _make_persistent_chat(tmp_path, monkeypatch, "sess-notify", delivered)
    chat._restore_tasks()

    # Deduplicated per pid: one notice for p3
    assert len(delivered) == 1
    tid, msg = delivered[0]
    assert tid == 1
    assert msg == "[automatic] background p3 (pytest -q) was running when modulus quit and is gone; restart it if it's still needed"


def test_recurring_timer_fires_repeatedly_and_stops_on_watchers_stop(tmp_path, monkeypatch):
    """schedule_wakeup(..., every=...) re-arms after each delivery, shows interval in /watchers, and stops on /watchers stop."""
    from tests.tool_parts import shell as shell_mod

    delivered: list[tuple[int, str]] = []
    chat = _make_persistent_chat(tmp_path, monkeypatch, "sess-recur", delivered)
    task1 = chat.tasks.tasks[1]
    inbox1 = chat._ensure_task_inbox(task1)

    with with_inbox(inbox1):
        res = shell_mod.schedule_wakeup(0.08, "check health", every=0.08)
    assert "recurring wake-up" in res and "every " in res

    # /watchers displays the recurring interval
    chat.watchers_command("")
    out = chat.console.export_text()
    assert "every " in out
    assert "check health" in out

    # Wait for at least 2 firings
    deadline = time.monotonic() + 2.0
    while len(delivered) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(delivered) >= 2
    assert all("check health" in m for _, m in delivered)

    # Stop via /watchers stop <id>
    watchers = inbox1.list_watchers()
    assert len(watchers) == 1
    wid = watchers[0]["id"]
    chat.watchers_command(f"stop {wid}")
    assert inbox1.list_watchers() == []

    count_after_stop = len(delivered)
    time.sleep(0.25)
    assert len(delivered) == count_after_stop


def test_new_command_clears_persisted_watchers(tmp_path, monkeypatch):
    """Nothing persists after /new — neither in the new session nor in the old session."""
    from modulus.core.sessions import session_tasks

    delivered: list[tuple[int, str]] = []
    chat = _make_persistent_chat(tmp_path, monkeypatch, "sess-new", delivered)
    task1 = chat.tasks.tasks[1]
    inbox1 = chat._ensure_task_inbox(task1)
    inbox1.schedule_wakeup(60.0, "should vanish on /new", every=60.0)
    task2 = chat.tasks.new("bg monitor")
    inbox2 = chat._ensure_task_inbox(task2)
    inbox2.schedule_wakeup(60.0, "secondary should vanish on /new")

    # Verify it was persisted before /new
    before = session_tasks("code", str(tmp_path), "sess-new")
    assert before and before[0].get("watchers")

    # Run /new
    chat.handle("/new", task=task1)
    assert inbox1.list_watchers() == []
    assert inbox2.list_watchers() == []

    # Neither the old session nor the new session has persisted watchers,
    # and the old session's task #1 keeps its original session_id.
    old_saved = session_tasks("code", str(tmp_path), "sess-new")
    assert not any(t.get("watchers") for t in old_saved)
    assert old_saved[0]["session_id"] == "sess-new"
    new_saved = session_tasks("code", str(tmp_path), chat.conversation)
    assert chat.conversation != "sess-new" and not any(t.get("watchers") for t in new_saved)


def test_a_lost_background_command_points_to_its_log(tmp_path, monkeypatch):
    from modulus.core.sessions import record_session

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    log = tmp_path / "p4.log"
    log.write_text("epoch 1 done\nepoch 2 done\n")
    record_session("code", str(tmp_path), "sess-log", tasks=[{
        "id": 1, "title": "", "session_id": "sess-log",
        "watchers": [{"kind": "notify", "pid": "p4", "command": "python train.py", "log": str(log)}]}])
    delivered: list[tuple[int, str]] = []
    chat = _make_persistent_chat(tmp_path, monkeypatch, "sess-log", delivered)
    chat._restore_tasks()
    assert f"what it printed until then is in {log}" in delivered[0][1]
