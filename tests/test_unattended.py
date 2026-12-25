# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for Phase H: approval policy for unattended automatic turns."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

from modulus.core.resources.human import NoOneToAsk, Unattended, ask_user, can_ask, is_unattended, unattended
from modulus.core.resources.llm.messages import LLMResponse
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
from tests.test_session_bus import make_chat

_FUNCS_DIR = str(Path(__file__).resolve().parent.parent / "modulus" / "templates" / "home" / "functions")
if _FUNCS_DIR not in sys.path:
    sys.path.insert(0, _FUNCS_DIR)

from code_tools import permissions  # noqa: E402
from code_tools import shell as code_shell  # noqa: E402


def test_auto_turn_run_command_refused_without_blocking_and_reported(tmp_path, monkeypatch):
    """An automatic turn's run_command approval is refused without blocking and reported in task + /watchers."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.delenv("UNATTENDED_APPROVAL_POLICY", raising=False)

    approval_results: list[str | None] = []
    done = threading.Event()

    def reply(text, *args, **kwargs):
        res = code_shell._approve("git push origin main")
        approval_results.append(res)
        done.set()
        return "done"

    chat = make_chat(reply)

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.run_request(chat.tasks.current, "[automatic] wake-up: check branch")
            for _ in range(50):
                if done.is_set():
                    break
                await asyncio.sleep(0.05)

            assert done.is_set(), "automatic turn blocked instead of refusing"
            assert approval_results and approval_results[0] is not None
            assert "needs a person's approval" in approval_results[0]

            refusals = list(chat.tasks.current.auto_refusals)
            assert any(
                "automatic turn refused: run `git push origin main` (needs approval); "
                "answer it yourself or allow it in permissions.toml" in line
                for line in refusals
            )

            # /watchers lists the refusal
            chat.handle("/watchers")
            transcript_text = "\n".join(str(x) for x in chat.tasks.current.transcript)
            assert "git push origin main" in transcript_text

    asyncio.run(_run())


def test_agent_started_task_ask_user_does_not_block(tmp_path, monkeypatch):
    """A question (ask_user) in an agent-started task raises Unattended without blocking."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    caught: list[Exception] = []
    done = threading.Event()

    def reply(text, *args, **kwargs):
        try:
            ask_user("Should I deploy to production?")
        except Exception as exc:
            caught.append(exc)
        done.set()
        return "stopped"

    chat = make_chat(reply)
    bg_task = chat.tasks.new("monitor deploy")
    bg_task.started_by_task = 1

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.run_request(bg_task, "[agent-started by task #1] monitor deploy")
            for _ in range(50):
                if done.is_set():
                    break
                await asyncio.sleep(0.05)

            assert done.is_set(), "agent-started task blocked on ask_user"
            assert len(caught) == 1
            assert isinstance(caught[0], Unattended)
            assert isinstance(caught[0], NoOneToAsk)
            assert any("Should I deploy to production?" in r for r in bg_task.auto_refusals)

    asyncio.run(_run())


def test_classifier_policy_approves_pytest_and_refuses_push_and_dangerous(tmp_path, monkeypatch):
    """Classifier policy approves pytest -q, refuses git push, and always refuses dangerous commands."""
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", "classifier")

    seen_commands: list[str] = []
    seen_systems: list[str | None] = []
    seen_timeouts: list[float | None] = []

    class FakeClassifierLLM:
        def chat(self, messages, system=None, tools=None, timeout=None):
            # Real LLM adapters only accept user/assistant/tool roles and take the prompt via system=
            assert all(m.role == "user" for m in messages), f"unexpected roles: {[m.role for m in messages]}"
            assert system and "unattended" in system.lower(), f"missing classifier system prompt: {system!r}"
            assert timeout is not None and timeout > 0
            seen_systems.append(system)
            seen_timeouts.append(timeout)
            user_msg = messages[-1].content or ""
            seen_commands.append(user_msg)
            if "pytest -q" in user_msg:
                return LLMResponse(text=json.dumps({"decision": "approve", "reason": "local test run"}))
            return LLMResponse(text=json.dumps({"decision": "refuse", "reason": "pushes to remote"}))

    monkeypatch.setattr(permissions, "_get_classifier_llm", lambda: FakeClassifierLLM())

    reported: list[str] = []
    with unattended(reported.append):
        # 1. pytest -q -> approved
        res_pytest = code_shell._approve("pytest -q")
        assert res_pytest is None
        assert len(seen_systems) == 1
        assert any("classifier approved" in r and "pytest -q" in r and "local test run" in r for r in reported)

        # 2. git push -> refused by classifier
        res_push = code_shell._approve("git push origin main")
        assert res_push is not None
        assert len(seen_systems) == 2
        assert "pushes to remote" in res_push
        assert any("classifier refused" in r and "git push origin main" in r and "pushes to remote" in r for r in reported)

        # 3. dangerous command -> always refused without calling classifier
        calls_before = len(seen_commands)
        res_danger = code_shell._approve("rm -rf /")
        assert res_danger is not None
        assert "dangerous" in res_danger
        assert len(seen_commands) == calls_before
        assert any("automatic turn refused" in r and "rm -rf /" in r and "dangerous" in r for r in reported)


def test_person_driven_turn_still_asks(tmp_path, monkeypatch):
    """Person-driven turns are unchanged: not unattended, can_ask() is True, and ask_user asks."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    observed: dict[str, object] = {}
    done = threading.Event()

    def reply(text, *args, **kwargs):
        observed["is_unattended"] = is_unattended()
        observed["can_ask"] = can_ask()
        observed["answer"] = ask_user("Run migration?", ["yes", "no"])
        done.set()
        return "ok"

    chat = make_chat(reply)
    chat._make_task_asker = lambda task: (lambda q, choices=None: "yes")  # type: ignore[method-assign]

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.run_request(chat.tasks.current, "please run the migration")
            for _ in range(50):
                if done.is_set():
                    break
                await asyncio.sleep(0.05)

            assert done.is_set()
            assert observed["is_unattended"] is False
            assert observed["can_ask"] is True
            assert observed["answer"] == "yes"

    asyncio.run(_run())


def test_classifier_policy_from_modulus_toml_vars_and_real_llm_builder(tmp_path, monkeypatch):
    """Policy is read from modulus.toml [vars] when env is unset, and _get_classifier_llm uses build_providers/build_llms."""
    from typer.testing import CliRunner

    from modulus.cli.main import app as cli_app
    from modulus.core.resources.llm.llm import LLM

    home = tmp_path / "home"
    monkeypatch.setenv("MODULUS_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    res = CliRunner().invoke(cli_app, ["update", "--home-only", "--ollama", "http://127.0.0.1:11434"])
    assert res.exit_code == 0, res.output

    toml_path = home / "modulus.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace(
            'UNATTENDED_APPROVAL_POLICY = "deny"',
            'UNATTENDED_APPROVAL_POLICY = "classifier"',
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("UNATTENDED_APPROVAL_POLICY", raising=False)
    monkeypatch.chdir(home)
    monkeypatch.setattr(permissions, "_CLASSIFIER_CACHE", None)

    assert permissions._unattended_approval_policy() == "classifier"
    llm = permissions._get_classifier_llm()
    assert isinstance(llm, LLM)
    # Second call returns the cached instance without re-loading the project
    assert permissions._get_classifier_llm() is llm

    # Builder errors are never an allow
    monkeypatch.setattr(permissions, "_get_classifier_llm", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    verdict = permissions.classify(code_shell.command_action("pytest -q"))
    assert verdict.answer == "none"
    assert "boom" in verdict.reason


def test_background_helper_from_person_turn_reports_refusals(tmp_path, monkeypatch):
    """A background helper spawned from a person-driven turn inherits the reporter and logs refusals."""
    import contextvars

    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    helper_done = threading.Event()
    helper_result: dict[str, object] = {}

    def reply(text, *args, **kwargs):
        ctx = contextvars.copy_context()

        def bg():
            with unattended():
                helper_result["denied"] = code_shell._approve("git push origin main")
            helper_done.set()

        t = threading.Thread(target=ctx.run, args=(bg,), daemon=True)
        t.start()
        t.join(timeout=5)
        return "ok"

    chat = make_chat(reply)

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.run_request(chat.tasks.current, "spawn a helper")
            assert helper_done.wait(timeout=5)
            assert helper_result["denied"] is not None
            assert any("git push origin main" in r for r in chat.tasks.current.auto_refusals)

    asyncio.run(_run())


def test_legacy_non_textual_path_enforces_unattended(tmp_path, monkeypatch):
    """Legacy non-Textual run_request path enters unattended mode on [automatic] turns and reports refusals."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    observed: dict[str, object] = {}

    def reply(text, *args, **kwargs):
        observed["is_unattended"] = is_unattended()
        observed["denied"] = code_shell._approve("git push origin main")
        return "ok"

    chat = make_chat(reply)
    assert chat._textual_app is None
    chat.run_request(chat.tasks.current, "[automatic] build finished")
    assert observed["is_unattended"] is True
    assert observed["denied"] is not None
    assert any("git push origin main" in r for r in chat.tasks.current.auto_refusals)
