# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Questions and approvals as cards in the full-screen chat: what they show, and how they're answered."""
import asyncio
import threading

import pytest

from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.tool_parts import shell
from tests.support.tui import make_demo_chat, run_with_timeout, screen_text

pytestmark = pytest.mark.slow


def test_textual_question_single_key_number_selection():
    """Pressing a choice number submits immediately without Enter; custom text still uses Enter."""

    async def _run():
        chat = make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)

            asked = {
                "question": "Run shell command?",
                "choices": ["Yes", "Always", "No"],
                "done": threading.Event(),
                "answer": "",
            }
            app._pending_question = asked
            app._refresh_bottom()
            await pilot.pause(0.05)

            # Pressing '2' alone should immediately pick "Always" without Enter
            await pilot.press("2")
            await pilot.pause(0.05)
            assert asked["done"].is_set()
            assert asked["answer"] == "Always"
            assert app._pending_question is None

            # Typing custom text containing a digit should NOT auto-submit on the digit
            asked2 = {
                "question": "Run shell command?",
                "choices": ["Yes", "No"],
                "done": threading.Event(),
                "answer": "",
            }
            app._pending_question = asked2
            app._refresh_bottom()
            await pilot.pause(0.05)

            await pilot.press("r", "u", "n", " ", "2")
            await pilot.pause(0.05)
            assert not asked2["done"].is_set()
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert asked2["done"].is_set()
            assert asked2["answer"] == "run 2"

    run_with_timeout(_run, timeout=10.0)


def test_an_approval_shows_the_command_as_code_and_where_it_runs():
    async def _run():
        chat = make_demo_chat(100, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 36)) as pilot:
            command = "chmod +x scripts/stats.sh && scripts/stats.sh"
            app._pending_question = {
                "id": "q1", "choices": ["yes", "yes, and don't ask again for `chmod`", "no"],
                "question": f"Run this command in uirepo?\n\n  $ {command}\n\nNeeds your approval: `chmod`",
                "from": {"agent": "code_quick", "approval": {"command": command, "where": "uirepo",
                                                             "needs": ["chmod"]}},
            }
            app._refresh_bottom()
            await pilot.pause(0.1)
            screen = screen_text(app)
            assert "Run a command" in screen and "code_quick" in screen and "in uirepo" in screen
            assert command in screen and "$ chmod" not in screen
            assert "`" not in screen               # inline code drawn, not typed
            assert "don't ask again for chmod" in screen

    asyncio.run(_run())


def test_an_approval_begins_with_what_the_agent_says_and_keeps_its_choices_in_sight():
    async def _run():
        app = ModulusTerminalApp(make_demo_chat(60, 24))
        async with app.run_test(size=(60, 24)) as pilot:
            command = "\n".join(f"touch file{n}" for n in range(40))
            app._pending_question = {
                "id": "q1", "choices": ["yes", "no"], "question": f"Run this command in uirepo?\n\n  $ {command}",
                "from": {"agent": "code", "destructive": True, "approval": {
                    "command": command, "where": "uirepo", "needs": ["touch"], "danger": "it replaces files",
                    "purpose": "Make [bold]files[/bold] " + "for the report " * 6}}}
            app._refresh_bottom()
            await pilot.pause(0.1)
            screen = screen_text(app)
            order = ["The agent says: Make [bold]files[/bold]", "in uirepo", "touch file0", "more lines", "Destructive: it",
                     "1. yes", "2. no", "enter submits"]
            assert all(part in screen for part in order), screen
            assert [screen.index(part) for part in order] == sorted(screen.index(part) for part in order), screen

    asyncio.run(_run())


@pytest.mark.parametrize("text, title", [("1", "Type text into a pane"),
                                         ("git reset --hard", "Type a destructive command into a pane")])
def test_an_approval_of_typed_text_says_so_in_its_title(text, title):
    async def _run():
        app = ModulusTerminalApp(make_demo_chat(100, 36))
        async with app.run_test(size=(100, 36)) as pilot:
            action = shell.command_action(text, pane="pane `chat` (block:9, opened by this session)")
            app._pending_question = {
                "id": "q1", "choices": ["yes", "no"], "question": action.question,
                "from": {"agent": "code_quick", "destructive": bool(action.destructive), "approval": action.details}}
            app._refresh_bottom()
            await pilot.pause(0.1)
            screen = screen_text(app)
            assert title in screen and "Run a" not in screen and "block:9" in screen

    asyncio.run(_run())


def test_review_asks_each_hunk_as_a_question_card_in_the_full_screen_chat(monkeypatch):
    """The arrow-key menu reads the terminal itself, which Textual owns: /review asks through the question card."""
    diff = ("--- a/pkg/calc.py\n+++ b/pkg/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n"
            "+    return a + b\n@@ -10,2 +10,2 @@\n def mul(a, b):\n-    return a\n+    return a * b\n")

    async def _run():
        chat = make_demo_chat(120, 36)
        task = chat.tasks.current
        task.requests.append({"started": 100.0, "text": "fix add", "at": 100.0})
        reverted: list[str] = []
        hooks = {"diff": lambda since, sid=None: diff, "revert": lambda patch: reverted.append(patch) or "Took back 1"}
        monkeypatch.setattr(chat, "_hook", lambda name: hooks.get(name))
        monkeypatch.setattr(chat, "_changes_hook", lambda: hooks["diff"])
        monkeypatch.setattr(chat, "_choose", lambda *a, **k: pytest.fail("the arrow-key menu ran inside Textual"))
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            for _ in range(40):
                await pilot.pause(0.05)
                if chat._textual_app is not None:
                    break
            app._dispatch_text("/review", task=task)
            for key in ("1", "2"):          # keep the first hunk, take back the second
                for _ in range(40):
                    await pilot.pause(0.05)
                    if "Hunk" in screen_text(app):
                        break
                assert "Hunk" in screen_text(app)
                await pilot.press(key)          # a number answers the card at once
                await pilot.pause(0.1)
            for _ in range(40):
                if reverted:
                    break
                await pilot.pause(0.05)
        assert len(reverted) == 1 and "return a * b" in reverted[0] and "return a + b" not in reverted[0]

    run_with_timeout(_run)
