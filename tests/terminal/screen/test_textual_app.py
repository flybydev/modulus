# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The full-screen chat's app: how it starts, what it shows, the history of what was typed, and how it ends."""
import asyncio
import threading
import time

import pytest
from rich.console import Console

from modulus.terminal import Activity
from modulus.terminal.dashboard import DashboardState
from modulus.terminal.dashboard.textual_screen import DashboardApp
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.tui import make_demo_chat, run_with_timeout, screen_text, type_text, until

pytestmark = pytest.mark.slow


@pytest.mark.parametrize("size", [(80, 24), (120, 36), (160, 45)])
def test_textual_dashboard_matches_rich_baseline(size):
    w, h = size

    async def _run():
        chat = make_demo_chat(w, h)
        # Render Rich baseline at same size
        c = Console(width=w, height=h, record=True, force_terminal=True)
        c.print(DashboardState(chat).render(width=w, height=h))
        baseline = c.export_text()

        # Render Textual DashboardApp at same size
        app = DashboardApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            textual_txt = screen_text(app)
            markers = [
                "Modulus Dashboard",
                "Machine",
                "Providers & Models",
                "Graphs",
                "claude-sonnet-4-6",
            ]
            if h >= 30:
                markers.append("Tasks, Agents & Subagents")
            for marker in markers:
                assert marker in baseline
                assert marker in textual_txt

            # Pressing q exits cleanly
            await pilot.press("q")
            await pilot.pause(0.05)

    run_with_timeout(_run)


def test_textual_worker_progress_events_do_not_deadlock():
    """Streaming many progress events from a worker thread while _tick refreshes must never deadlock."""
    async def _run():
        chat = make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            act = Activity(chat.console, show_thinking=True, reports=chat.reports, input_box=app._snapshot_input)
            chat._active_activity = act
            done = threading.Event()
            worker_exc: list[BaseException] = []

            def _worker():
                try:
                    act.on_event({"event": "step", "flow": "code", "step": "coder", "agent": "coder", "depth": 0})
                    for i in range(40):
                        act.on_event({"event": "delta", "flow": "code", "step": "coder", "kind": "thinking", "text": f"step {i} "})
                        act.on_event({"event": "tool", "flow": "code", "step": "coder", "name": "read_file", "arguments": f"file_{i}.py"})
                        act.on_event({"event": "tool_done", "flow": "code", "step": "coder", "result": f"ok {i}"})
                        act.on_event({"event": "turn_done", "flow": "code", "step": "coder", "text": f"checked {i}", "input_tokens": 100, "output_tokens": 20})
                    act.on_event({"event": "step_done", "flow": "code", "step": "coder", "depth": 0})
                except BaseException as e:
                    worker_exc.append(e)
                finally:
                    done.set()

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            # Actively drive _tick / flush_buffered / _refresh_bottom on the main thread concurrently
            deadline = time.monotonic() + 8.0
            while not done.is_set() and time.monotonic() < deadline:
                app._tick()
                await pilot.pause(0.01)
            t.join(timeout=2.0)
            assert done.is_set(), "Worker thread deadlocked while streaming progress events"
            assert not worker_exc, f"Worker raised: {worker_exc[0]}"
            chat._active_activity = None
            await until(lambda: any(last in screen_text(app) for last in ("file_39.py", "checked 39")),
                        "the last of the worker's lines is shown")

    run_with_timeout(_run, timeout=10.0)


def test_textual_ctrl_c_quits_without_toast_popups():
    """Pressing Ctrl+C twice must quit cleanly without Textual's stacking toast notifications."""
    async def _run():
        chat = make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)

            # Type a draft, then first Ctrl+C: clears draft, warns in transcript, no toast popups
            await pilot.press("h", "i")
            await pilot.pause(0.05)
            await pilot.press("ctrl+c")
            await pilot.pause(0.05)
            with chat._input_lock:
                assert chat._draft == ""
            assert len(app._notifications) == 0
            assert not app._user_quit
            txt = screen_text(app)
            assert "Press Ctrl+C again to quit" in txt

            # Second Ctrl+C within 2s: exit cleanly
            await pilot.press("ctrl+c")
            await pilot.pause(0.05)
            assert len(app._notifications) == 0
            assert app._user_quit is True
            assert app.return_value is True

    run_with_timeout(_run, timeout=10.0)


def test_textual_slash_q_quits():
    async def _run():
        chat = make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            await pilot.press("/", "q", "enter")
            await pilot.pause(0.05)
            assert app._user_quit is True
            assert app.return_value is True

    run_with_timeout(_run, timeout=10.0)


def test_textual_history_navigation_and_persistence(tmp_path, monkeypatch):
    """Up/Down arrows cycle through current and persisted message history even if #transcript is clicked/focused."""
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path))
    hist_dir = tmp_path / "history"
    hist_dir.mkdir(parents=True, exist_ok=True)
    (hist_dir / "coder.txt").write_text(
        "# 2026-01-01 00:00:00\n+from previous session\n\n",
        encoding="utf-8",
    )

    async def _run():
        chat = make_demo_chat(120, 24)
        chat.handle = lambda text: True
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 24)) as pilot:
            await pilot.pause(0.05)
            log = app.query_one("#transcript")
            assert log.can_focus is False

            # Submit two messages
            await type_text(app, "first message")
            await pilot.press("enter")
            await pilot.pause(0.05)

            await type_text(app, "second message")
            await pilot.press("enter")
            await pilot.pause(0.05)

            # Clicking the transcript must not steal focus or Up/Down keys
            await pilot.click("#transcript")
            await pilot.pause(0.05)

            await pilot.press("up")
            await pilot.pause(0.05)
            assert chat._draft == "second message"

            await pilot.press("up")
            await pilot.pause(0.05)
            assert chat._draft == "first message"

            await pilot.press("up")
            await pilot.pause(0.05)
            assert chat._draft == "from previous session"

            await pilot.press("down")
            await pilot.pause(0.05)
            assert chat._draft == "first message"

            await pilot.press("down")
            await pilot.pause(0.05)
            assert chat._draft == "second message"

            await pilot.press("down")
            await pilot.pause(0.05)
            assert chat._draft == ""

    run_with_timeout(_run, timeout=10.0)

    # A fresh session loads the messages recorded above from disk
    chat2 = make_demo_chat(120, 24)
    assert chat2._history[-3:] == ["from previous session", "first message", "second message"]


def test_quit_confirms_when_other_task_is_running(tmp_path):
    """Ctrl+D and /quit ask once when another task is working; 'no' keeps running, 'yes' exits and pauses it."""
    from modulus.core.runs import RunStore

    store = RunStore(tmp_path, "coder")
    t2_started = threading.Event()
    t2_paused = threading.Event()
    rec_holder: list = []

    def _push(node, text, session_id, on_event, event):
        rec = store.create("run-quit-p2", node, text, session_id)
        rec_holder.append(rec)
        t2_started.set()
        event.cancel.wait(timeout=5.0)
        if event.cancel.is_set():
            rec.set(status="paused")
            event.error = {"stopped": True, "message": "Stopped by user"}
            t2_paused.set()

    async def _run():
        chat = make_demo_chat(120, 30)
        chat.source.deployment.name = "coder"
        chat.source.deployment.push = _push
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            # Task 1 is idle and focused; start task 2 in the background
            chat.parallel_command("long running task")
            assert t2_started.wait(timeout=3.0)
            t2 = chat.tasks.tasks[2]
            assert chat.tasks.focused == 1
            assert t2.status == "running"

            # Ctrl+D while task 1 is idle and task 2 is running -> shows confirmation prompt
            await pilot.press("ctrl+d")
            await pilot.pause(0.05)
            assert app.is_running
            assert app._pending_question is not None
            assert "1 task is working" in app._pending_question["question"]
            assert app._pending_question["choices"] == ["yes", "no"]

            # Answer "no" -> dismisses prompt, app stays open, task 2 keeps running
            await pilot.press("2")
            await pilot.pause(0.05)
            assert app.is_running
            assert app._pending_question is None
            assert t2.status == "running"
            assert not t2.event.cancel.is_set()

            # /quit while task 2 is still running -> shows confirmation prompt again
            await type_text(app, "/quit")
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert app.is_running
            assert app._pending_question is not None
            assert "1 task is working" in app._pending_question["question"]

            # Answer "yes" -> exits and cancels/pauses task 2 so its run is resumable
            await pilot.press("1")
            await pilot.pause(0.1)

        assert app._user_quit is True
        assert t2_paused.wait(timeout=3.0)
        assert rec_holder and store.get(rec_holder[0].id).status == "paused"

    run_with_timeout(_run, timeout=15.0)


def test_textual_chat_sends_its_first_message_once_mounted(monkeypatch):
    sent = []

    async def _run():
        chat = make_demo_chat(100, 36)
        chat.first_message = "fix the flaky test"
        app = ModulusTerminalApp(chat)
        monkeypatch.setattr(app, "_dispatch_text", lambda text, task=None: sent.append(text))
        async with app.run_test(size=(100, 36)):
            await until(lambda: sent and "> fix the flaky test" in screen_text(app), "the message is sent and shown")
            assert sent == ["fix the flaky test"]
            assert chat.first_message is None
            assert "> fix the flaky test" in screen_text(app)

    asyncio.run(_run())


def test_a_chat_runs_the_app_with_the_mouse_and_a_headless_one_without_a_terminal(monkeypatch):
    calls = []
    monkeypatch.setattr(ModulusTerminalApp, "run", lambda self, **kw: calls.append(kw) or True)
    chat = make_demo_chat(100, 36)
    chat.headless = True
    chat.deployment.config.nodes = {}
    chat.run()
    assert calls == [{"headless": True}]
    chat = make_demo_chat(120, 24)
    chat.interactive = True
    chat.run()
    assert len(calls) == 2 and calls[1].get("mouse", True) is True
