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
    from code_tools import shell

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
