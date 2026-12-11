# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for out-of-band notifications (`notify_person` tool and automatic chat hooks)."""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

from rich.console import Console

from modulus.core.resources import notify
from modulus.core.resources.notify import Notifier, with_notifier
from modulus.core.resources.runtime.terminal.chat import TerminalChat
from modulus.core.resources.runtime.terminal_protocols import TerminalReports


def _load_code_tools():
    home_funcs = Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions"
    if str(home_funcs) not in sys.path:
        sys.path.insert(0, str(home_funcs))
    spec = importlib.util.spec_from_file_location("modulus_home_code", home_funcs / "code.py")
    assert spec is not None and spec.loader is not None
    code_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(code_mod)
    from code_tools import meta as meta_mod

    return code_mod, meta_mod


class _FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_notify_person_delivers_title_subtitle_text_and_osc(monkeypatch):
    calls: list[dict] = []

    def fake_deliver(title, subtitle, text, urgency="normal", *, reports=None):
        calls.append(
            {"title": title, "subtitle": subtitle, "text": text, "urgency": urgency, "reports": reports}
        )
        if reports is not None:
            reports.status("blocked" if urgency == "high" else "done", text, kind="question" if urgency == "high" else None, force=True)
        return "fake"

    monkeypatch.setattr(notify, "deliver_notification", fake_deliver)
    code_mod, _ = _load_code_tools()

    tty = _FakeTTY()
    reports = TerminalReports(tty)
    notifier = Notifier(subtitle="my-repo", reports=reports, enabled=True, max_per_hour=10)
    with with_notifier(notifier):
        res = code_mod.notify_person("Build finished with 2 failures", urgency="high")

    assert res.startswith("Notified (high):")
    assert len(calls) == 1
    assert calls[0]["title"] == "modulus"
    assert calls[0]["subtitle"] == "my-repo"
    assert calls[0]["text"] == "Build finished with 2 failures"
    assert calls[0]["urgency"] == "high"
    assert "\x1b]7501;state=blocked:kind=question" in tty.getvalue()


def test_notify_person_cap_refuses(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        notify,
        "deliver_notification",
        lambda title, subtitle, text, urgency="normal", *, reports=None: calls.append({"text": text}) or "fake",
    )
    code_mod, _ = _load_code_tools()

    notifier = Notifier(subtitle="my-repo", enabled=True, max_per_hour=2)
    with with_notifier(notifier):
        r1 = code_mod.notify_person("First")
        r2 = code_mod.notify_person("Second")
        r3 = code_mod.notify_person("Third")

    assert r1.startswith("Notified")
    assert r2.startswith("Notified")
    assert "cap reached" in r3.lower()
    assert len(calls) == 2


def test_notify_person_switch_turns_it_off(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        notify,
        "deliver_notification",
        lambda title, subtitle, text, urgency="normal", *, reports=None: calls.append({"text": text}) or "fake",
    )
    code_mod, meta_mod = _load_code_tools()

    # Via Notifier(enabled=False)
    notifier = Notifier(subtitle="my-repo", enabled=False, max_per_hour=10)
    with with_notifier(notifier):
        res = code_mod.notify_person("Should not send")
    assert "disabled" in res.lower()
    assert calls == []

    # Via [vars] NOTIFY_PERSON = "off" in TerminalChat
    class _OffDeployment:
        vars = {"NOTIFY_PERSON": "off"}

    class _OffSource:
        deployment = _OffDeployment()

    chat = TerminalChat(_OffSource(), "term", console=Console(file=io.StringIO(), highlight=False))
    with with_notifier(chat._get_notifier()):
        res2 = code_mod.notify_person("Also should not send")
    assert "disabled" in res2.lower()
    assert calls == []


def test_notify_person_scrubs_secrets_and_clips(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        notify,
        "deliver_notification",
        lambda title, subtitle, text, urgency="normal", *, reports=None: calls.append({"text": text}) or "fake",
    )
    code_mod, _ = _load_code_tools()

    secret_token = "sk-ant-api03-SECRETVALUE1234567890ABCDEF"
    long_msg = f"Failed with token={secret_token} " + ("x" * 300)
    notifier = Notifier(subtitle="my-repo", enabled=True, max_per_hour=10)
    with with_notifier(notifier):
        code_mod.notify_person(long_msg)

    assert len(calls) == 1
    sent = calls[0]["text"]
    assert secret_token not in sent
    assert len(sent) <= notify.MAX_TEXT_LENGTH
    assert sent.endswith("...")


def test_unattended_refusal_notifies_once_per_10_minutes(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        notify,
        "deliver_notification",
        lambda title, subtitle, text, urgency="normal", *, reports=None: calls.append(
            {"title": title, "subtitle": subtitle, "text": text, "urgency": urgency}
        ) or "fake",
    )

    class _DummyDeployment:
        vars = {"NOTIFY_PERSON": "on"}

    class _DummySource:
        deployment = _DummyDeployment()

    chat = TerminalChat(_DummySource(), "term", console=Console(file=io.StringIO(), highlight=False))
    task = chat.tasks.tasks[1]
    task_console = Console(file=io.StringIO(), highlight=False)
    reporter = chat._make_unattended_reporter(task, task_console)

    # First refusal triggers a notification
    reporter("Run command?\n$ git push origin main")
    assert len(calls) == 1
    assert calls[0]["title"] == "modulus"
    assert calls[0]["urgency"] == "high"
    assert "refused" in calls[0]["text"]

    # Second refusal within 10 minutes for the same task does NOT trigger another
    reporter("Run command?\n$ rm -rf build")
    assert len(calls) == 1

    # Classifier approval does not notify even for a different task
    task2 = chat.tasks.new()
    reporter2 = chat._make_unattended_reporter(task2, task_console)
    reporter2("automatic turn classifier approved: run `pytest` (read-only tests)")
    assert len(calls) == 1


def test_auto_cap_reached_notifies_once(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        notify,
        "deliver_notification",
        lambda title, subtitle, text, urgency="normal", *, reports=None: calls.append(
            {"title": title, "text": text, "urgency": urgency}
        ) or "fake",
    )

    class _DummyDeployment:
        vars = {"NOTIFY_PERSON": "on", "AUTO_MAX_TURNS_PER_HOUR": "1"}

    class _DummySource:
        deployment = _DummyDeployment()

    chat = TerminalChat(_DummySource(), "term", console=Console(file=io.StringIO(), highlight=False))
    task = chat.tasks.tasks[1]
    inbox = chat._ensure_task_inbox(task)
    inbox.record_auto_turn()

    # Delivering an automatic message when cap is reached notifies once
    chat._deliver_automatic(task, "[automatic] wake")
    assert len(calls) == 1
    assert "paused" in calls[0]["text"]
    assert calls[0]["urgency"] == "high"

    # A second delivery does not notify again
    chat._deliver_automatic(task, "[automatic] wake 2")
    assert len(calls) == 1
