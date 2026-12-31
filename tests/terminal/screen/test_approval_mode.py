# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shift+Tab and the mode commands in the full-screen chat: the approval mode, shown and changed at any time."""
import asyncio
import threading

import pytest
from code_tools.approvals import permissions

from modulus.terminal import Activity, TerminalChat
from modulus.terminal.dashboard.textual_screen import DashboardScreen
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.tui import make_demo_chat, run_with_timeout, screen_text, type_text

pytestmark = pytest.mark.slow


def _approvals_chat() -> TerminalChat:
    """A chat with the code agent's own chat node, whose approvals setting is the chat's mode."""
    import tomllib

    from modulus.cli.commands.init import HOME_TEMPLATE

    chat = make_demo_chat(100, 30)
    with open(f"{HOME_TEMPLATE}/flows/code.toml", "rb") as f:
        chat.deployment.config.nodes["chat"].params = tomllib.load(f)["node"]["chat"]
    return chat


def _transcript(app) -> str:
    return "\n".join(line.text for line in app.query_one("#transcript").lines)


def test_shift_tab_cycles_the_approval_mode_idle_and_leaves_the_draft():
    from modulus.core import settings

    async def _run():
        chat = _approvals_chat()
        rebuilt = threading.Semaphore(0)
        chat.source.apply_settings = lambda: rebuilt.release() or {"ok": True}
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            assert "auto mode · enter sends" in screen_text(app)
            await pilot.press("h", "e", "y", "left")
            for value in ("allow", "ask", "auto", "allow"):
                await pilot.press("shift+tab")
                await pilot.pause(0.05)
                assert settings.var("CODE_APPROVALS") == value
                assert f"{value} mode · enter sends" in screen_text(app)
                assert f"{value} mode for this chat, now" in _transcript(app)
                assert (chat._draft, chat._cursor) == ("hey", 2)
                assert rebuilt.acquire(timeout=5)
            chat.handle("/permissions mode ask")
            app._refresh_bottom()
            await pilot.pause(0.05)
            assert "ask mode · enter sends" in screen_text(app)

    run_with_timeout(_run)


def test_shift_tab_reaches_the_request_that_is_running():

    async def _run():
        chat = _approvals_chat()
        seen: list[str] = []
        started, go_on, done = threading.Event(), threading.Event(), threading.Event()

        def request(task, _text):
            task.activity = Activity(chat.console)
            seen.append(permissions.approval_mode())
            started.set()
            go_on.wait(10)
            seen.append(permissions.approval_mode())
            task.activity = None
            done.set()

        chat.run_request = request  # type: ignore[method-assign]
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            try:
                await pilot.pause(0.05)
                await pilot.press("g", "o", "enter")
                assert await asyncio.to_thread(started.wait, 5)
                await pilot.press("n", "e", "x", "t")
                app._refresh_bottom()
                await pilot.pause(0.05)
                assert "auto mode · enter queues message" in screen_text(app)
                await pilot.press("shift+tab")
                await pilot.pause(0.05)
                assert "allow mode · enter queues message" in screen_text(app)
                assert chat._draft == "next" and not chat._queued
            finally:
                go_on.set()
            assert await asyncio.to_thread(done.wait, 5)
            assert seen == ["auto", "allow"]

    run_with_timeout(_run)


def test_shift_tab_in_a_question_keeps_the_answer_being_typed_and_doesnt_answer_an_approval():
    from modulus.core import settings

    async def _run():
        chat = _approvals_chat()
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            answer: list[str] = []
            asking = threading.Thread(target=lambda: answer.append(
                chat._make_task_asker(chat.tasks.current)("Which one?", None)), daemon=True)
            asking.start()
            for _ in range(100):
                if app._pending_question is not None:
                    break
                await pilot.pause(0.05)
            await pilot.press("o", "n", "shift+tab", "e")
            await pilot.pause(0.05)
            assert settings.var("CODE_APPROVALS") == "allow" and answer == []
            assert "Which one?" in screen_text(app)
            await pilot.press("enter")
            await asyncio.to_thread(asking.join, 5)
            assert answer == ["one"]

            asked = {"question": "Run it?", "choices": ["yes", "no"], "answer": None, "done": threading.Event()}
            chat.tasks.current.questions.append(asked)
            await pilot.press("shift+tab")
            await pilot.pause(0.05)
            assert settings.var("CODE_APPROVALS") == "ask"
            assert list(chat.tasks.current.questions) == [asked] and not asked["done"].is_set()
            chat.tasks.current.questions.clear()

    run_with_timeout(_run)


def test_shift_tab_in_the_dashboard_changes_nothing():
    from modulus.core import settings

    async def _run():
        chat = _approvals_chat()
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            await pilot.press("h", "e", "y")
            before = _transcript(app)
            app.open_dashboard()
            await pilot.pause(0.1)
            assert isinstance(app.screen, DashboardScreen)
            await pilot.press("shift+tab")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DashboardScreen) and settings.all_vars() == {}
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, DashboardScreen)
            assert chat._draft == "hey" and _transcript(app) == before
            # Back in the chat it cycles again
            await pilot.press("shift+tab")
            assert settings.var("CODE_APPROVALS") == "allow"

    run_with_timeout(_run)


def test_the_mode_command_typed_while_a_request_runs_is_not_queued():
    from modulus.core import settings

    async def _run():
        chat = _approvals_chat()
        started, go_on, done = threading.Event(), threading.Event(), threading.Event()

        def request(task, _text):
            task.activity = Activity(chat.console)
            started.set()
            go_on.wait(10)
            task.activity = None
            done.set()

        chat.run_request = request  # type: ignore[method-assign]
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            try:
                await pilot.pause(0.05)
                await pilot.press("g", "o", "enter")
                assert await asyncio.to_thread(started.wait, 5)
                await type_text(app, "/permissions mode ask")
                await pilot.press("enter")
                await pilot.pause(0.1)
                assert settings.var("CODE_APPROVALS") == "ask" and not chat._queued and not done.is_set()
                assert "ask mode · enter queues message" in screen_text(app)
            finally:
                go_on.set()
            assert await asyncio.to_thread(done.wait, 5)

    run_with_timeout(_run)


def test_a_flow_without_a_mode_shows_none_and_shift_tab_does_nothing():
    from modulus.core import settings

    async def _run():
        chat = make_demo_chat(100, 30)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            before = _transcript(app)
            await pilot.press("shift+tab")
            await pilot.pause(0.05)
            assert " mode ·" not in screen_text(app)
            assert settings.all_vars() == {} and _transcript(app) == before
            chat.tasks.current.activity = Activity(chat.console)
            app._refresh_bottom()
            await pilot.pause(0.05)
            busy = screen_text(app)
            assert "enter queues message" in busy and " mode ·" not in busy
            chat.tasks.current.activity = None

    run_with_timeout(_run)
