# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Textual UI & visual regression tests for ModulusTerminalApp and DashboardScreen."""
from __future__ import annotations

import asyncio
import pathlib
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core.resources.runtime.dashboard import DashboardState
from modulus.core.resources.runtime.dashboard.textual_screen import DashboardApp, DashboardScreen
from modulus.core.resources.runtime.terminal import Activity, TerminalChat
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp

from .tui_helpers import at_last_line, resized, type_text, until

pytestmark = pytest.mark.slow


def _make_demo_chat(width: int = 120, height: int = 36) -> TerminalChat:
    agent = SimpleNamespace(llm=SimpleNamespace(get_model=lambda: "claude-sonnet-4-6"))
    flow = SimpleNamespace(agent_names=lambda: ["coder"], agents={"coder": agent})
    node_cfg = SimpleNamespace(params={"title": "Modulus Code"})
    deployment = SimpleNamespace(
        name="coder",
        root=pathlib.Path.cwd(),
        memories={},
        flows={"code": flow},
        config=SimpleNamespace(nodes={"chat": node_cfg}),
        info=lambda: {"nodes": [{"name": "chat", "flows": ["code"]}]},
    )
    console = Console(width=width, height=height, force_terminal=True)
    return TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id="sess1", console=console)


def _run_with_timeout(coro_fn, timeout: float = 15.0) -> None:
    """Run an async Textual test with a hard wall-clock timeout that catches OS-lock deadlocks."""
    exc: list[BaseException] = []

    def _target() -> None:
        try:
            asyncio.run(asyncio.wait_for(coro_fn(), timeout=timeout))
        except BaseException as e:
            exc.append(e)

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    t.join(timeout=timeout + 2.0)
    if t.is_alive():
        pytest.fail(f"Textual test deadlocked / timed out after {timeout}s")
    if exc:
        raise exc[0]


def _export_screen_text(app) -> str:
    """Capture the current Textual compositor screen as plain text lines."""
    width = app.size.width
    height = app.size.height
    c = Console(width=width, height=height, record=True, force_terminal=True, file=open("/dev/null", "w"))
    c.print(app.screen._compositor)
    return c.export_text()


def test_textual_btw_wheel_routing():
    """The wheel scrolls the /btw box over its rows and the transcript elsewhere."""
    from textual import events
    from textual.widgets import RichLog, Static

    async def _run():
        chat = _make_demo_chat(100, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 36)) as pilot:
            await pilot.pause(0.05)
            log = app.query_one("#transcript", RichLog)
            for i in range(120):
                app.write_transcript(f"output line {i}")
            await at_last_line(log)
            log.scroll_to(y=20, animate=False)
            await until(lambda: log.scroll_y == 20, "it's scrolled back")
            live = app.query_one("#live-area", Static)

            async def wheel(screen_y: int) -> None:
                # Dispatch like a terminal wheel report: the screen finds the widget under the cell.
                app.screen._forward_event(
                    events.MouseScrollDown(None, 2, screen_y, 0, 1, 0, False, False, False, 2, screen_y)
                )
                await pilot.pause(0.1)

            def scroll() -> int:
                return chat._view.btw_panel["scroll"]

            # Short answer: no layout, so the wheel goes to the transcript even over the box.
            chat._view.open_btw(1, "short?")
            chat._view.update_btw(1, status="done", answer="Port 8000.")
            app._refresh_bottom()
            await pilot.pause(0.05)
            assert app._btw_layout is None
            before = log.scroll_y
            await wheel(live.region.bottom - 2)
            assert log.scroll_y > before

            # Long answer: over the box's rows the box scrolls and the transcript stays.
            chat._view.update_btw(1, status="done", answer="\n".join(f"n {i}" for i in range(40)))
            app._refresh_bottom()
            await pilot.pause(0.05)
            layout = app._btw_layout
            assert layout is not None
            before = log.scroll_y
            await wheel(live.region.bottom - 2)
            assert scroll() > 0
            assert log.scroll_y == before

            # Over the transcript (above the box) the transcript scrolls and the box stays.
            top = live.region.bottom - layout["rows"] - 1
            box = scroll()
            await wheel(top)
            assert log.scroll_y > before
            assert scroll() == box

    _run_with_timeout(_run)


def _approvals_chat() -> TerminalChat:
    """A chat with the code agent's own chat node, whose approvals setting is the chat's mode."""
    import tomllib

    from modulus.cli.commands.init import HOME_TEMPLATE

    chat = _make_demo_chat(100, 30)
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
            assert "auto mode · enter sends" in _export_screen_text(app)
            await pilot.press("h", "e", "y", "left")
            for value in ("allow", "ask", "auto", "allow"):
                await pilot.press("shift+tab")
                await pilot.pause(0.05)
                assert settings.var("CODE_APPROVALS") == value
                assert f"{value} mode · enter sends" in _export_screen_text(app)
                assert f"{value} mode for this chat, now" in _transcript(app)
                assert (chat._draft, chat._cursor) == ("hey", 2)
                assert rebuilt.acquire(timeout=5)
            chat.handle("/permissions mode ask")
            app._refresh_bottom()
            await pilot.pause(0.05)
            assert "ask mode · enter sends" in _export_screen_text(app)

    _run_with_timeout(_run)


def test_shift_tab_reaches_the_request_that_is_running():
    from modulus.cli.commands.init import HOME_TEMPLATE
    from modulus.core.build import load_function

    load_function(f"{HOME_TEMPLATE}/functions/code.permit")    # puts code_tools on sys.path
    from code_tools import permissions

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
                assert "auto mode · enter queues message" in _export_screen_text(app)
                await pilot.press("shift+tab")
                await pilot.pause(0.05)
                assert "allow mode · enter queues message" in _export_screen_text(app)
                assert chat._draft == "next" and not chat._queued
            finally:
                go_on.set()
            assert await asyncio.to_thread(done.wait, 5)
            assert seen == ["auto", "allow"]

    _run_with_timeout(_run)


def test_shift_tab_works_while_an_approval_waits_and_doesnt_answer_it():
    from modulus.core import settings

    async def _run():
        chat = _approvals_chat()
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            asked = {"question": "Run it?", "choices": ["yes", "no"], "answer": None, "done": threading.Event()}
            chat.tasks.current.questions.append(asked)
            await pilot.press("shift+tab")
            await pilot.pause(0.05)
            assert settings.var("CODE_APPROVALS") == "allow"
            assert list(chat.tasks.current.questions) == [asked] and not asked["done"].is_set()
            chat.tasks.current.questions.clear()

    _run_with_timeout(_run)


def test_shift_tab_in_a_question_keeps_the_answer_being_typed():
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
            assert "Which one?" in _export_screen_text(app)
            await pilot.press("enter")
            await asyncio.to_thread(asking.join, 5)
            assert answer == ["one"]

    _run_with_timeout(_run)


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

    _run_with_timeout(_run)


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
                assert "ask mode · enter queues message" in _export_screen_text(app)
            finally:
                go_on.set()
            assert await asyncio.to_thread(done.wait, 5)

    _run_with_timeout(_run)


def test_a_flow_without_a_mode_shows_none_and_shift_tab_does_nothing():
    from modulus.core import settings

    async def _run():
        chat = _make_demo_chat(100, 30)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause(0.05)
            before = _transcript(app)
            await pilot.press("shift+tab")
            await pilot.pause(0.05)
            assert " mode ·" not in _export_screen_text(app)
            assert settings.all_vars() == {} and _transcript(app) == before
            chat.tasks.current.activity = Activity(chat.console)
            app._refresh_bottom()
            await pilot.pause(0.05)
            busy = _export_screen_text(app)
            assert "enter queues message" in busy and " mode ·" not in busy
            chat.tasks.current.activity = None

    _run_with_timeout(_run)


def test_textual_btw_and_parallel_views():
    async def _run():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            # Open /btw panel
            chat._view.open_btw(1, "what port?")
            chat._view.update_btw(1, status="done", answer="Port 8000.")
            app._refresh_bottom()
            await pilot.pause(0.05)
            txt = _export_screen_text(app)
            assert "what port?" in txt
            assert "Port 8000." in txt
            assert "esc to dismiss" in txt

            # Esc dismisses /btw
            await pilot.press("escape")
            await pilot.pause(0.05)
            txt_after = _export_screen_text(app)
            assert "what port?" not in txt_after

            # Open /parallel task view (focus task 2)
            t = chat.tasks.new("refactor parser")
            t.status = "running"
            t.started = 0.0
            t.doing = "Running pytest"
            chat._selected_task = t.id
            app.focus_task(t.id)
            app._refresh_bottom()
            await pilot.pause(0.05)
            ptxt = _export_screen_text(app)
            assert "refactor parser" in ptxt
            assert "Running pytest" in ptxt
            assert "tasks:" in ptxt

    _run_with_timeout(_run)


@pytest.mark.parametrize("size", [(80, 24), (120, 36), (160, 45)])
def test_textual_dashboard_matches_rich_baseline(size):
    w, h = size

    async def _run():
        chat = _make_demo_chat(w, h)
        # Render Rich baseline at same size
        c = Console(width=w, height=h, record=True, force_terminal=True)
        c.print(DashboardState(chat).render(width=w, height=h))
        baseline = c.export_text()

        # Render Textual DashboardApp at same size
        app = DashboardApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            textual_txt = _export_screen_text(app)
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

    _run_with_timeout(_run)


def test_textual_chat_pushes_and_exits_dashboard_screen():
    async def _run():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            app.open_dashboard()
            await pilot.pause(0.1)
            assert isinstance(app.screen, DashboardScreen)
            txt = _export_screen_text(app)
            assert "Modulus Dashboard" in txt

            # Esc returns to main chat screen
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, DashboardScreen)
            txt_back = _export_screen_text(app)
            assert "Modulus Code" in txt_back

    _run_with_timeout(_run)


def test_textual_chat_resizes_banner_and_has_no_horizontal_scrollbar():
    """Shrinking and growing the terminal must reflow the top banner box and never show a horizontal scrollbar."""
    async def _run():
        chat = _make_demo_chat(140, 40)
        chat.deployment.root = pathlib.Path(
            "/tmp/modulus-workspace/projects/very-long-project-directory-name-for-resize-testing"
        )
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(140, 40)) as pilot:
            await pilot.pause(0.1)
            widths = {}
            for target_w, target_h in [(140, 40), (80, 24), (60, 20), (120, 36)]:
                await pilot.resize_terminal(target_w, target_h)
                await resized(app, target_w, target_h)
                await until(lambda: "╮" in _export_screen_text(app), f"the banner's top is shown at {target_w}x{target_h}")
                await pilot.pause(0.1)
                txt = _export_screen_text(app)
                lines = txt.splitlines()
                # Find the top border of the orange banner box
                top_borders = [ln.strip() for ln in lines if "╭" in ln and "╮" in ln]
                assert top_borders, f"Banner top border clipped or missing at {target_w}x{target_h}:\n{txt}"
                box_width = len(top_borders[0])
                assert box_width <= target_w, f"Banner box width {box_width} exceeded {target_w}"
                widths[target_w] = box_width
                # No horizontal scrollbar should ever appear above the input
                log = app.query_one("#transcript")
                assert not log.show_horizontal_scrollbar, f"Horizontal scrollbar appeared at {target_w}x{target_h}"
                # Input prompt remains visible
                assert ">" in txt
            assert widths[60] < widths[80] <= widths[120]

    _run_with_timeout(_run)


def test_textual_resize_across_all_screens():
    """Resizing works cleanly across /btw, /parallel, ask_user, and /dashboard."""
    async def _run():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)

            # 1. /btw open + resize
            chat._view.open_btw(1, "what port?")
            chat._view.update_btw(1, status="done", answer="Port 8000.")
            app._refresh_bottom()
            await pilot.resize_terminal(70, 24)
            await pilot.pause(0.08)
            txt = _export_screen_text(app)
            assert "what port?" in txt and "Port 8000." in txt
            await pilot.press("escape")
            await pilot.pause(0.05)

            # 2. /parallel open + resize
            t = chat.tasks.new("refactor parser")
            t.status = "running"
            t.started = 0.0
            t.doing = "Running pytest"
            chat._selected_task = t.id
            app.focus_task(t.id)
            app._refresh_bottom()
            await pilot.resize_terminal(90, 28)
            await pilot.pause(0.08)
            txt = _export_screen_text(app)
            assert "refactor parser" in txt
            app.focus_task(1)
            chat._selected_task = None

            # 3. ask_user panel + resize
            import threading
            asked = {"question": "Proceed with deploy?", "choices": ["yes", "no"], "answer": None, "done": threading.Event()}
            app.request_user_answer(asked)
            await pilot.resize_terminal(75, 24)
            await pilot.pause(0.08)
            txt = _export_screen_text(app)
            assert "Proceed with deploy?" in txt
            await pilot.press("1", "enter")
            await pilot.pause(0.05)
            assert asked["done"].is_set() and asked["answer"] == "yes"

            # 4. /dashboard + resize
            app.open_dashboard()
            await pilot.pause(0.1)
            await pilot.resize_terminal(80, 24)
            await pilot.pause(0.1)
            txt = _export_screen_text(app)
            assert "Modulus Dashboard" in txt
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert "Modulus Code" in _export_screen_text(app)

    _run_with_timeout(_run)


def test_textual_worker_progress_events_do_not_deadlock():
    """Streaming many progress events from a worker thread while _tick refreshes must never deadlock."""
    async def _run():
        chat = _make_demo_chat(120, 36)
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
            await until(lambda: any(last in _export_screen_text(app) for last in ("file_39.py", "checked 39")),
                        "the last of the worker's lines is shown")

    _run_with_timeout(_run, timeout=10.0)


def test_textual_idle_enter_with_parallel_selected_and_slash_autocomplete_no_deadlock():
    """Pressing Enter while idle with a parallel task selected or slash autocomplete open must not deadlock on _input_lock."""
    async def _run():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)

            # 1. Task selected, empty draft -> Enter focuses task without deadlocking
            t = chat.tasks.new("audit locks")
            t.status = "running"
            t.started = 0.0
            t.doing = "Checking locks"
            chat._selected_task = t.id
            app._refresh_bottom()
            await pilot.pause(0.05)

            await pilot.press("enter")
            await pilot.pause(0.05)
            assert chat.tasks.focused == t.id
            txt = _export_screen_text(app)
            assert "audit locks" in txt

            # Return to task 1 and clear selection
            app.focus_task(1)
            chat._selected_task = None

            # 2. Slash autocomplete open -> Enter accepts command without deadlocking
            await pilot.press("/", "h", "e")
            await pilot.pause(0.05)
            await pilot.press("enter")
            await pilot.pause(0.05)
            with chat._input_lock:
                assert chat._draft.startswith("/help")

    _run_with_timeout(_run, timeout=10.0)


def test_textual_ctrl_c_quits_without_toast_popups():
    """Pressing Ctrl+C twice must quit cleanly without Textual's stacking toast notifications."""
    async def _run():
        chat = _make_demo_chat(120, 36)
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
            txt = _export_screen_text(app)
            assert "Press Ctrl+C again to quit" in txt

            # Second Ctrl+C within 2s: exit cleanly
            await pilot.press("ctrl+c")
            await pilot.pause(0.05)
            assert len(app._notifications) == 0
            assert app._user_quit is True
            assert app.return_value is True

    _run_with_timeout(_run, timeout=10.0)


def test_textual_ctrl_d_and_slash_q_quit():
    """Ctrl+D on empty idle prompt, Ctrl+Q, and /q must all exit cleanly."""
    async def _run_ctrl_d():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            await pilot.press("ctrl+d")
            await pilot.pause(0.05)
            assert app._user_quit is True
            assert app.return_value is True

    async def _run_ctrl_q():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            await pilot.press("ctrl+q")
            await pilot.pause(0.05)
            assert app._user_quit is True
            assert app.return_value is True

    async def _run_slash_q():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            await pilot.press("/", "q", "enter")
            await pilot.pause(0.05)
            assert app._user_quit is True
            assert app.return_value is True

    _run_with_timeout(_run_ctrl_d, timeout=10.0)
    _run_with_timeout(_run_ctrl_q, timeout=10.0)
    _run_with_timeout(_run_slash_q, timeout=10.0)


def test_textual_question_single_key_number_selection():
    """Pressing a choice number submits immediately without Enter; custom text still uses Enter."""
    import threading

    async def _run():
        chat = _make_demo_chat(120, 36)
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

    _run_with_timeout(_run, timeout=10.0)


def test_textual_hides_internal_scrollbar_and_enables_mouse(monkeypatch):
    """#transcript hides Textual's scrollbar (avoiding double scrollbars) and run() enables mouse scrolling."""
    async def _run():
        chat = _make_demo_chat(120, 24)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 24)) as pilot:
            await pilot.pause(0.05)
            for i in range(60):
                app.write_transcript(f"line {i}")
            await pilot.pause(0.05)
            log = app.query_one("#transcript")
            assert log.styles.scrollbar_size_vertical == 0
            assert log.styles.scrollbar_size_horizontal == 0

    _run_with_timeout(_run, timeout=10.0)

    seen: dict[str, object] = {}

    def fake_run(self, *args, **kwargs):
        seen["kwargs"] = kwargs
        return True

    monkeypatch.setattr(ModulusTerminalApp, "run", fake_run)
    chat = _make_demo_chat(120, 24)
    chat.interactive = True
    chat.run()
    assert seen["kwargs"].get("mouse", True) is True


def test_textual_mouse_scroll_scrolls_transcript_not_history():
    """Mouse wheel events scroll #transcript (even over the bottom dock) and never browse chat history."""
    async def _run():
        chat = _make_demo_chat(120, 24)
        chat._record_history("older prompt", persist=False)
        chat._record_history("latest prompt", persist=False)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 24)) as pilot:
            await pilot.pause(0.05)
            for i in range(80):
                app.write_transcript(f"output line {i}")
            log = app.query_one("#transcript")
            await at_last_line(log)
            bottom_y = log.scroll_y
            assert bottom_y > 0

            # Scroll up while hovering over the transcript
            await pilot.hover("#transcript")
            from textual import events as textual_events
            log.post_message(
                textual_events.MouseScrollUp(
                    log, 5, 5, 0, 0, 0, False, False, False
                )
            )
            await until(lambda: log.scroll_y < bottom_y, "the wheel scrolls the transcript up")
            after_up = log.scroll_y
            assert chat._history_idx is None
            assert chat._draft == ""

            # Writing new output while scrolled up must not snap back to the bottom
            app.write_transcript("new output while scrolled up")
            await pilot.pause(0.05)
            assert log.scroll_y == after_up

            # Scroll up while hovering over the bottom input dock (bubbles to app)
            live_area = app.query_one("#live-area")
            live_area.post_message(
                textual_events.MouseScrollUp(
                    live_area, 5, 0, 0, 0, 0, False, False, False
                )
            )
            await until(lambda: log.scroll_y < after_up, "the wheel over the dock scrolls the transcript up")
            after_dock_up = log.scroll_y
            assert chat._history_idx is None
            assert chat._draft == ""

            # Scroll down over the bottom input dock
            live_area.post_message(
                textual_events.MouseScrollDown(
                    live_area, 5, 0, 0, 0, 0, False, False, False
                )
            )
            await until(lambda: log.scroll_y > after_dock_up, "the wheel over the dock scrolls the transcript down")
            assert chat._history_idx is None
            assert chat._draft == ""

            # Scrolling back to the bottom resumes auto-scroll on new output
            log.scroll_end(animate=False)
            await at_last_line(log)
            prev_bottom = log.scroll_y
            app.write_transcript("new output at bottom")
            await until(lambda: log.is_vertical_scroll_end and log.scroll_y > prev_bottom, "it follows the new line")

    _run_with_timeout(_run, timeout=10.0)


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
        chat = _make_demo_chat(120, 24)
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

    _run_with_timeout(_run, timeout=10.0)

    # A fresh session loads the messages recorded above from disk
    chat2 = _make_demo_chat(120, 24)
    assert chat2._history[-3:] == ["from previous session", "first message", "second message"]


def _richlog_text(app: ModulusTerminalApp) -> str:
    from textual.widgets import RichLog

    log = app.query_one("#transcript", RichLog)
    return "\n".join(strip.text for strip in log.lines)


def test_textual_task_switching_repaints_transcript_and_restores_exact_text():
    """Switching to task 2 shows only task 2's transcript; switching back restores task 1 exactly."""
    from rich.text import Text

    from modulus.core.resources.runtime.terminal.task import _TaskConsole

    async def _run():
        chat = _make_demo_chat(120, 28)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause(0.05)

            t1 = chat.tasks.tasks[1]
            t2 = chat.tasks.new("audit auth module")
            c1 = _TaskConsole(chat, t1)
            c2 = _TaskConsole(chat, t2)

            c1.print(Text("> fix login bug"))
            c1.print(Text("  ✓ read_file auth.py"))
            c1.print(Text("Fixed login bug in auth.py."))
            await pilot.pause(0.05)

            t1_before = _richlog_text(app)
            assert "fix login bug" in t1_before
            assert "read_file auth.py" in t1_before
            assert "Fixed login bug in auth.py." in t1_before

            # Populate task 2 while unfocused
            c2.print(Text("> audit auth module"))
            c2.print(Text("  ✓ search token_verify"))
            c2.print(Text("Auth audit complete: no issues."))
            await pilot.pause(0.05)

            # Switch to task 2 via alt+right
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2

            t2_text = _richlog_text(app)
            assert "audit auth module" in t2_text
            assert "search token_verify" in t2_text
            assert "Auth audit complete: no issues." in t2_text
            assert "fix login bug" not in t2_text
            assert "Fixed login bug in auth.py." not in t2_text

            # Switch back to task 1 via alt+left and compare exact rendered text
            await pilot.press("alt+left")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 1
            assert _richlog_text(app) == t1_before

    _run_with_timeout(_run, timeout=10.0)


def test_textual_unfocused_task_output_never_reaches_richlog_until_focused():
    """Output for an unfocused task must not write to #transcript until that task is focused."""
    from rich.text import Text
    from textual.widgets import RichLog

    from modulus.core.resources.runtime.terminal.task import _TaskConsole

    async def _run():
        chat = _make_demo_chat(120, 28)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("background stream")
            c2 = _TaskConsole(chat, t2)

            log = app.query_one("#transcript", RichLog)
            writes_while_unfocused = 0
            orig_write = log.write

            def _counting_write(*args, **kwargs):
                nonlocal writes_while_unfocused
                writes_while_unfocused += 1
                return orig_write(*args, **kwargs)

            log.write = _counting_write  # type: ignore[method-assign]
            try:
                for i in range(5):
                    c2.print(Text(f"bg-stream-line-{i}"))
                await pilot.pause(0.05)
                assert writes_while_unfocused == 0
                assert "bg-stream-line-0" not in _richlog_text(app)
            finally:
                log.write = orig_write  # type: ignore[method-assign]

            # Focus task 2 via /task 2 and verify the buffered transcript appears
            assert chat.handle("/task 2") is True
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2
            rendered = _richlog_text(app)
            for i in range(5):
                assert f"bg-stream-line-{i}" in rendered

    _run_with_timeout(_run, timeout=10.0)


def test_textual_dock_shows_focused_task_activity_spinner_and_status():
    """The bottom dock renders the focused task's Activity spinner/status, not another task's."""
    from rich.console import Console
    from textual.widgets import Static

    from modulus.core.resources.runtime.terminal.task import _TaskConsole

    async def _run():
        chat = _make_demo_chat(120, 28)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("run tests")
            t2.status = "running"
            act2 = Activity(_TaskConsole(chat, t2), show_thinking=False, input_box=app._snapshot_input)
            act2.on_event({"event": "tool", "tool": "run_tests", "detail": "pytest -q"})
            t2.activity = act2

            def _dock_text() -> str:
                live = app.query_one("#live-area", Static)
                c = Console(width=120, force_terminal=False)
                with c.capture() as cap:
                    c.print(live.content)
                return cap.get()

            # Task 1 is focused and idle: dock must not show task 2's spinner/status
            app._refresh_bottom()
            await pilot.pause(0.05)
            dock1 = _dock_text()
            assert "ctrl+c to stop" not in dock1
            assert "Working" not in dock1

            # Focus task 2: dock must show task 2's Activity spinner and status
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2
            dock2 = _dock_text()
            assert "ctrl+c to stop" in dock2
            assert "Working" in dock2

            # Switch back to task 1: dock returns to idle chrome
            await pilot.press("alt+left")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 1
            dock1_again = _dock_text()
            assert "ctrl+c to stop" not in dock1_again
            assert "Working" not in dock1_again

    _run_with_timeout(_run, timeout=10.0)


def _calls_made(fn) -> int:
    """How many function calls fn makes on this thread: its work, whatever else the machine is doing."""
    calls = 0

    def _count(_frame, event, _arg):
        nonlocal calls
        if event in ("call", "c_call"):
            calls += 1

    before = sys.getprofile()
    sys.setprofile(_count)
    try:
        fn()
    finally:
        sys.setprofile(before)
    return calls


def test_focus_task_repaints_2000_items_quickly():
    """Switching to a task draws each line of its transcript once, and the work grows with the lines, not their square."""
    from rich.text import Text
    from textual.widgets import RichLog

    async def _run():
        chat = _make_demo_chat(120, 36)
        tasks = {}
        for size in (500, 2000):
            tasks[size] = chat.tasks.new(f"{size} lines")
            tasks[size].transcript = [Text(f"line {i} sample output from tool execution") for i in range(size)]
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)
            log = app.query_one("#transcript", RichLog)
            work = {}
            for size, task in tasks.items():
                work[size] = _calls_made(lambda task=task: app.focus_task(task.id))
                assert chat.tasks.current is task
                assert len(log.lines) == size

            def _draw_once():
                # Textual's own write, so that one of ours that does more counts against the repaint
                RichLog.clear(log)
                for item in tasks[2000].transcript:
                    RichLog.write(log, item, width=app._transcript_width(), scroll_end=False)

            once = _calls_made(_draw_once)
            assert work[2000] < 1.5 * once, f"{work[2000]} calls, and {once} to draw the lines once"
            assert work[2000] < 5 * work[500], f"4 times the lines took {work[2000] / work[500]:.1f} times the calls"

    _run_with_timeout(_run)


def test_focus_task_while_streaming_shows_every_line_exactly_once():
    """Streaming into a task from a worker thread while switching to it neither drops nor duplicates lines."""
    from rich.text import Text

    from modulus.core.resources.runtime.terminal.task import _TaskConsole

    async def _run():
        chat = _make_demo_chat(120, 28)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("streaming task")
            c2 = _TaskConsole(chat, t2)
            # Deterministic race: a worker prints to focused task 2 (appending to
            # task.transcript and queuing _TranscriptWrite on Textual's message queue),
            # then focus_task repaints BEFORE the queued _TranscriptWrite is handled.
            # Without generation filtering, STALE-RACE-LINE would appear twice.
            app.focus_task(t2.id)
            await pilot.pause(0.05)
            race_posted = threading.Event()

            def _post_race_line():
                c2.print(Text("STALE-RACE-LINE"))
                race_posted.set()

            race_th = threading.Thread(target=_post_race_line, daemon=True)
            race_th.start()
            assert race_posted.wait(timeout=2.0)
            race_th.join(timeout=2.0)
            # Repaint immediately before awaiting pilot.pause(), while _TranscriptWrite is still queued
            app.focus_task(t2.id)
            await pilot.pause(0.05)
            assert _richlog_text(app).count("STALE-RACE-LINE") == 1

            total = 80
            started = threading.Event()
            done = threading.Event()

            def _stream():
                started.set()
                for i in range(total):
                    c2.print(Text(f"STREAM-TOKEN-{i:03d}"))
                    if i % 5 == 0:
                        time.sleep(0.001)
                done.set()

            worker = threading.Thread(target=_stream, daemon=True)
            worker.start()
            assert started.wait(timeout=2.0)

            # Switch to task 2 mid-stream, and switch away and back to exercise generation filtering
            app.focus_task(t2.id)
            await pilot.pause(0.01)
            app.focus_task(1)
            await pilot.pause(0.01)
            app.focus_task(t2.id)

            assert done.wait(timeout=5.0)
            worker.join(timeout=2.0)
            await pilot.pause(0.1)

            rendered = _richlog_text(app)
            for i in range(total):
                token = f"STREAM-TOKEN-{i:03d}"
                assert rendered.count(token) == 1, f"{token} appeared {rendered.count(token)} times"

    _run_with_timeout(_run, timeout=15.0)


def test_textual_background_task_ask_shows_needs_approval_and_unblocks_on_switch():
    """Task 2 asking while task 1 is focused: no panel on task 1, 'needs approval' in list + OSC, panel on switch."""
    import io

    from modulus.core.resources.runtime.terminal_protocols import TerminalReports

    async def _run():
        chat = _make_demo_chat(120, 30)
        osc_buf = io.StringIO()
        osc_buf.isatty = lambda: True  # type: ignore[method-assign]
        chat.reports = TerminalReports(stream=osc_buf, title="Modulus")
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("deploy service")
            t2.status = "running"
            answer_box: list[str] = []
            ask_done = threading.Event()

            def _worker():
                asker = chat._make_task_asker(t2)
                answer_box.append(asker("Allow deploy?", ["Yes", "No"]))
                ask_done.set()

            th = threading.Thread(target=_worker, daemon=True)
            th.start()

            await until(lambda: t2.status == "waiting", "task 2 is waiting")
            await until(lambda: "needs approval" in _export_screen_text(app), "the task list shows it")
            await until(lambda: "a task needs you" in osc_buf.getvalue(), "the terminal is told")

            # Task 1 is focused: no question panel on task 1, task list shows 'needs approval'
            screen1 = _export_screen_text(app)
            assert "Allow deploy?" not in screen1
            assert "needs approval" in screen1

            # OSC 7501 and OSC 0 reflect "a task needs you" even while unfocused
            osc_out = osc_buf.getvalue()
            assert "\x1b]7501;" in osc_out
            assert "\x1b]0;" in osc_out
            assert "a task needs you" in osc_out

            # Switch to task 2: question panel appears
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == t2.id
            screen2 = _export_screen_text(app)
            assert "Allow deploy?" in screen2

            # Answer '1' ("Yes"): unblocks task 2
            await pilot.press("1")
            await pilot.pause(0.05)
            assert ask_done.wait(timeout=2.0)
            th.join(timeout=2.0)
            assert answer_box == ["Yes"]
            assert t2.status == "running"

    _run_with_timeout(_run, timeout=15.0)


def test_textual_two_tasks_asking_at_once_route_answers_independently():
    """Two tasks asking concurrently each receive their own answer."""
    async def _run():
        chat = _make_demo_chat(120, 30)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t1 = chat.tasks.tasks[1]
            t1.status = "running"
            t2 = chat.tasks.new("second task")
            t2.status = "running"

            ans1: list[str] = []
            ans2: list[str] = []
            done1 = threading.Event()
            done2 = threading.Event()

            def _w1():
                ans1.append(chat._make_task_asker(t1)("Question for task 1?", ["Alpha", "Beta"]))
                done1.set()

            def _w2():
                ans2.append(chat._make_task_asker(t2)("Question for task 2?", ["Gamma", "Delta"]))
                done2.set()

            th1 = threading.Thread(target=_w1, daemon=True)
            th2 = threading.Thread(target=_w2, daemon=True)
            # Task 1 asks strictly first
            th1.start()
            await until(lambda: t1.status == "waiting", "task 1 is waiting")

            # Task 2 asks second while task 1 is focused
            th2.start()
            await until(lambda: t2.status == "waiting", "task 2 is waiting")
            await until(lambda: "Question for task 1?" in _export_screen_text(app), "task 1's question is shown")
            await pilot.pause(0.05)

            # While task 1 is focused, task 1's question is shown and task 2's never appears
            screen1 = _export_screen_text(app)
            assert "Question for task 1?" in screen1
            assert "Question for task 2?" not in screen1

            # Switch to task 2 and answer task 2 FIRST (out of arrival order)
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2
            assert "Question for task 2?" in _export_screen_text(app)
            await pilot.press("1")
            await pilot.pause(0.05)
            assert done2.wait(timeout=2.0)
            assert ans2 == ["Gamma"]
            assert not done1.is_set()
            assert t1.status == "waiting"

            # Switch back to task 1 and answer task 1 ('2' -> "Beta")
            await pilot.press("alt+left")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 1
            assert "Question for task 1?" in _export_screen_text(app)
            await pilot.press("2")
            await pilot.pause(0.05)
            assert done1.wait(timeout=2.0)
            assert ans1 == ["Beta"]
            th1.join(timeout=2.0)
            th2.join(timeout=2.0)

    _run_with_timeout(_run, timeout=15.0)


def test_textual_run_command_approval_in_task_2(tmp_path, monkeypatch):
    """A real run_command approval prompt from code_tools in task 2 can be approved after switching."""
    import sys

    from modulus.core.resources.human import asking

    tools_dir = str(pathlib.Path(__file__).resolve().parents[1] / "modulus" / "templates" / "home" / "functions")
    monkeypatch.syspath_prepend(tools_dir)
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    from code_tools.shell import run_command

    async def _run():
        chat = _make_demo_chat(120, 30)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("run python snippet")
            t2.status = "running"
            result_box: list[str] = []
            cmd_done = threading.Event()
            cmd = f'{sys.executable} -c "print(\'approved_ok\')"'

            def _worker():
                with asking(chat._make_task_asker(t2)):
                    result_box.append(run_command(cmd))
                cmd_done.set()

            th = threading.Thread(target=_worker, daemon=True)
            th.start()

            deadline = time.monotonic() + 3.0
            while t2.status != "waiting" and time.monotonic() < deadline:
                await pilot.pause(0.02)
            assert t2.status == "waiting"

            # Switch to task 2 and approve ('1' = Yes)
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            await pilot.press("1")
            await pilot.pause(0.05)

            assert cmd_done.wait(timeout=5.0)
            th.join(timeout=2.0)
            assert result_box and "approved_ok" in result_box[0]

    _run_with_timeout(_run, timeout=15.0)


def test_textual_quit_while_task_2_waits_raises_no_one_to_ask():
    """Quitting while task 2 is waiting cancels its question with NoOneToAsk and exits promptly."""
    from modulus.core.resources.human import NoOneToAsk

    async def _run():
        chat = _make_demo_chat(120, 30)
        app = ModulusTerminalApp(chat)
        exc_box: list[BaseException] = []
        worker_done = threading.Event()

        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("waiting task")
            t2.status = "running"

            def _worker():
                try:
                    chat._make_task_asker(t2)("Approve dangerous action?", ["Yes", "No"])
                except BaseException as exc:
                    exc_box.append(exc)
                finally:
                    worker_done.set()

            th = threading.Thread(target=_worker, daemon=True)
            th.start()

            deadline = time.monotonic() + 5.0
            while t2.status != "waiting" and time.monotonic() < deadline:
                await pilot.pause(0.02)
            assert t2.status == "waiting"

            # Quit via Ctrl+Q while task 1 is focused and task 2 is waiting: promptly, not when the question times out
            # (seconds, not a tight bound: a CI runner with two cores and tests in parallel is slow)
            t0 = time.monotonic()
            await pilot.press("ctrl+q")
            await pilot.pause(0.05)

            assert worker_done.wait(timeout=5.0)
            th.join(timeout=5.0)
            assert time.monotonic() - t0 < 5.0
            assert len(exc_box) == 1 and isinstance(exc_box[0], NoOneToAsk)
        assert app.return_value is True
        assert not app.is_running

    _run_with_timeout(_run, timeout=20.0)


def test_textual_multiple_questions_on_one_task_keeps_waiting_until_all_answered():
    """Answering the first of two queued questions on one task shows the second and keeps status='waiting'."""
    import io

    from modulus.core.resources.runtime.terminal_protocols import TerminalReports

    async def _run():
        chat = _make_demo_chat(120, 30)
        osc_buf = io.StringIO()
        osc_buf.isatty = lambda: True  # type: ignore[method-assign]
        chat.reports = TerminalReports(stream=osc_buf, title="Modulus")
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            t2 = chat.tasks.new("two-question task")
            t2.status = "running"
            ans_a: list[str] = []
            ans_b: list[str] = []
            done_a = threading.Event()
            done_b = threading.Event()

            def _qa():
                ans_a.append(chat._make_task_asker(t2)("First question?", ["Yes", "No"]))
                done_a.set()

            def _qb():
                ans_b.append(chat._make_task_asker(t2)("Second question?", ["Allow", "Deny"]))
                done_b.set()

            th_a = threading.Thread(target=_qa, daemon=True)
            th_b = threading.Thread(target=_qb, daemon=True)
            th_a.start()
            await until(lambda: len(t2.questions) == 1, "the first question is asked")
            th_b.start()
            await until(lambda: len(t2.questions) == 2, "the second question is asked")

            # Focus task 2 and answer the first question
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert "First question?" in _export_screen_text(app)
            await pilot.press("1")
            await pilot.pause(0.05)
            assert done_a.wait(timeout=2.0)
            assert ans_a == ["Yes"]

            # Second question is still queued: task 2 must remain 'waiting'
            assert t2.status == "waiting"
            assert "Second question?" in _export_screen_text(app)

            # Answer second question: task 2 transitions back to 'running'
            await pilot.press("2")
            await pilot.pause(0.05)
            assert done_b.wait(timeout=2.0)
            assert ans_b == ["Deny"]
            assert t2.status == "running"
            th_a.join(timeout=2.0)
            th_b.join(timeout=2.0)

    _run_with_timeout(_run, timeout=15.0)


def test_textual_osc_blocked_survives_focused_activity_and_clears_on_bg_done():
    """OSC 'blocked' is not overwritten by focused task activity, and clears when bg task finishes."""
    import io

    from modulus.core.resources.runtime.terminal_protocols import TerminalReports

    chat = _make_demo_chat(120, 30)
    osc_buf = io.StringIO()
    osc_buf.isatty = lambda: True  # type: ignore[method-assign]
    chat.reports = TerminalReports(stream=osc_buf, title="Modulus")

    t2 = chat.tasks.new("bg waiting")
    t2.status = "waiting"
    chat._update_task_reports()
    assert "a task needs you" in osc_buf.getvalue()

    # Focused task's Activity proxy must not overwrite 'blocked' while task 2 is waiting
    osc_buf.seek(0)
    osc_buf.truncate(0)
    proxy = chat._task_reports_proxy()
    proxy.status("working", "coder is working")
    assert osc_buf.getvalue() == ""

    # Once task 2 finishes and no tasks remain running/waiting, _update_task_reports emits idle
    t2.status = "done"
    chat._update_task_reports()
    assert "idle" in osc_buf.getvalue()


def test_textual_interjection_goes_to_focused_task_2_not_task_1():
    """Typing and steering while task 2 runs and is focused interjects into task 2, never task 1."""
    from modulus.core.resources.human import drain_interjections, steer_requested

    t1_started = threading.Event()
    t2_started = threading.Event()
    t2_steered = threading.Event()
    t2_enter_interjected = threading.Event()
    release_t1 = threading.Event()
    t1_interjections: list[str] = []
    t2_interjections: list[str] = []
    unexpected_pushes: list[str] = []

    def _push(node, text, session_id, on_event, event):
        if text == "run task 1":
            t1_started.set()
            release_t1.wait(timeout=5.0)
            t1_interjections.extend(drain_interjections())
            event.response = "t1 done"
        elif text == "run task 2":
            t2_started.set()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not t2_enter_interjected.is_set():
                if not t2_steered.is_set() and steer_requested():
                    got = drain_interjections()
                    if got:
                        t2_interjections.extend(got)
                        t2_steered.set()
                elif t2_steered.is_set():
                    got = drain_interjections()
                    if got:
                        t2_interjections.extend(got)
                        t2_enter_interjected.set()
                time.sleep(0.01)
            event.response = "t2 done"
        else:
            unexpected_pushes.append(text)
            event.response = f"unexpected: {text}"

    async def _run():
        chat = _make_demo_chat(120, 30)
        chat.source.deployment.push = _push
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            # Start task 1 running via Enter on task 1
            await type_text(app, "run task 1")
            await pilot.press("enter")
            assert t1_started.wait(timeout=3.0)

            # Start task 2 via /parallel and focus task 2
            chat.parallel_command("run task 2")
            assert t2_started.wait(timeout=3.0)
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2

            # Shared input history: pressing Up on task 2 recalls task 1's submitted prompt
            await pilot.press("up")
            await pilot.pause(0.02)
            assert chat._draft == "run task 1"
            await pilot.press("down")
            await pilot.pause(0.02)
            assert chat._draft == ""

            # Type an interjection while task 2 is focused and both tasks run, then steer with ctrl+o
            await type_text(app, "steer task two")
            await pilot.press("ctrl+o")
            await pilot.pause(0.05)

            assert t2_steered.wait(timeout=3.0)
            assert t2_interjections == ["steer task two"]

            # Release task 1 so task 1 becomes idle; verify it never received task 2's interjection
            release_t1.set()
            deadline = time.monotonic() + 3.0
            while chat.tasks.tasks[1].status == "running" and time.monotonic() < deadline:
                await pilot.pause(0.02)
            assert t1_interjections == []

            # Task 1 is now idle while task 2 is still running: Enter must queue onto task 2
            # and deliver via drain_interjections() without launching a concurrent push
            await type_text(app, "enter interject t2")
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert t2_enter_interjected.wait(timeout=3.0)
            assert t2_interjections == ["steer task two", "enter interject t2"]
            assert unexpected_pushes == []

    _run_with_timeout(_run, timeout=15.0)


def test_textual_queued_message_for_task_1_survives_switching_and_renders_per_task():
    """Task 1's queued message survives switching to task 2 and back, renders only on task 1, and idle task 2 accepts Enter."""
    t1_started = threading.Event()
    release_t1 = threading.Event()
    t1_calls: list[str] = []
    t2_calls: list[str] = []
    t2_done = threading.Event()

    def _push(node, text, session_id, on_event, event):
        if text == "slow task 1":
            t1_calls.append(text)
            t1_started.set()
            release_t1.wait(timeout=5.0)
            event.response = "t1 first done"
        elif text == "queued for t1":
            t1_calls.append(text)
            event.response = "t1 queued done"
        elif text == "direct on t2":
            t2_calls.append(text)
            event.response = "t2 direct done"
            t2_done.set()
        else:
            event.response = f"other: {text}"

    async def _run():
        chat = _make_demo_chat(120, 30)
        chat.source.deployment.push = _push
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            # Start task 1 running
            await type_text(app, "slow task 1")
            await pilot.press("enter")
            assert t1_started.wait(timeout=3.0)

            # Queue a message on task 1 while it is running
            await type_text(app, "queued for t1")
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert list(chat.tasks.tasks[1].queued) == ["queued for t1"]
            assert "queued for t1" in _export_screen_text(app)

            # Leave a shared draft and switch to idle task 2
            await type_text(app, "direct on t2")
            await pilot.pause(0.05)
            chat.tasks.new("idle task 2")
            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2

            # Task 1's queued message must not render on task 2, while the draft is shared
            assert "queued for t1" not in _export_screen_text(app)
            assert chat._draft == "direct on t2"

            # Task 2 is idle: Enter submits immediately to task 2 even though task 1 is still running
            await pilot.press("enter")
            assert t2_done.wait(timeout=3.0)
            assert t2_calls == ["direct on t2"]

            # Switch back to task 1: queued message survived and renders again
            await pilot.press("alt+left")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 1
            assert list(chat.tasks.tasks[1].queued) == ["queued for t1"]
            assert "queued for t1" in _export_screen_text(app)

            # Release task 1 and verify its queued follow-up runs on task 1
            release_t1.set()
            deadline = time.monotonic() + 3.0
            while len(t1_calls) < 2 and time.monotonic() < deadline:
                await pilot.pause(0.02)
            assert t1_calls == ["slow task 1", "queued for t1"]

    _run_with_timeout(_run, timeout=15.0)


def test_textual_task_2_queued_followup_runs_in_same_session_without_recording_last_session(tmp_path, monkeypatch):
    """After task 2 finishes, its queued follow-up runs in task 2's session_id without overwriting last_session."""
    from modulus.core.sessions import list_sessions, record_session

    monkeypatch.setenv("MODULUS_HOME", str(tmp_path))
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    t2_first_started = threading.Event()
    release_t2_first = threading.Event()
    t2_followup_done = threading.Event()
    seen: list[tuple[str, str]] = []

    def _push(node, text, session_id, on_event, event):
        seen.append((session_id, text))
        if text == "first task 2 prompt":
            t2_first_started.set()
            release_t2_first.wait(timeout=5.0)
            event.response = "t2 turn 1 done"
        elif text == "followup for task 2":
            event.response = "t2 turn 2 done"
            t2_followup_done.set()
        else:
            event.response = f"other: {text}"

    async def _run():
        chat = _make_demo_chat(120, 30)
        chat.source.deployment.name = "coder"
        chat.source.deployment.push = _push
        record_session("coder", str(tmp_path), chat.session_id, "main session")
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause(0.05)

            # Task 1 is idle; start task 2 via /parallel and focus task 2
            chat.parallel_command("first task 2 prompt")
            assert t2_first_started.wait(timeout=3.0)
            t2 = chat.tasks.tasks[2]
            assert t2.session_id != chat.session_id

            await pilot.press("alt+right")
            await pilot.pause(0.05)
            assert chat.tasks.focused == 2

            # Task 2 is running (while task 1 is idle): Enter must queue on task 2
            await type_text(app, "followup for task 2")
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert list(t2.queued) == ["followup for task 2"]

            # Release task 2's first turn: queued follow-up must run in task 2's same session_id
            release_t2_first.set()
            assert t2_followup_done.wait(timeout=3.0)
            assert seen == [
                (t2.session_id, "first task 2 prompt"),
                (t2.session_id, "followup for task 2"),
            ]

            # Session-recording rule: task 2 must NOT overwrite the folder's last session with t2.session_id
            recorded_ids = [e["id"] for e in list_sessions("coder", str(tmp_path))]
            assert recorded_ids == [chat.session_id]
            assert t2.session_id not in recorded_ids

    _run_with_timeout(_run, timeout=15.0)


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
        chat = _make_demo_chat(120, 30)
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

    _run_with_timeout(_run, timeout=15.0)


def test_textual_transcript_text_selection_and_copy():
    """Dragging across #transcript selects text (including when scrolled) and Ctrl+C copies it."""
    from textual.widgets import RichLog

    async def _run():
        chat = _make_demo_chat(100, 24)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 24)) as pilot:
            await pilot.pause(0.05)
            log = app.query_one("#transcript", RichLog)
            log.clear()
            for i in range(40):
                app._write_transcript_now(f"line-{i:02d} alpha beta gamma")
            await pilot.pause(0.05)

            # Scroll to top so line-00 is at y=0 of #transcript
            log.scroll_home(animate=False)
            await pilot.pause(0.05)

            # Drag across "alpha beta" on line-00 (columns 8..17 inclusive)
            await pilot.mouse_down(log, offset=(8, 0))
            await pilot.hover(log, offset=(17, 0))
            await pilot.mouse_up(log, offset=(17, 0))
            await pilot.pause(0.05)

            selected = app.screen.get_selected_text()
            assert selected == "alpha beta", f"expected 'alpha beta', got {selected!r}"

            # Ctrl+C copies selected text to clipboard without quitting
            await pilot.press("ctrl+c")
            await pilot.pause(0.05)
            assert app.is_running
            assert app.clipboard == "alpha beta"

            # Scroll down and select across two lines
            log.scroll_to(y=10, animate=False)
            await pilot.pause(0.05)
            await pilot.mouse_down(log, offset=(0, 0))
            await pilot.hover(log, offset=(6, 1))
            await pilot.mouse_up(log, offset=(6, 1))
            await pilot.pause(0.05)

            selected_multi = app.screen.get_selected_text()
            assert selected_multi == "line-10 alpha beta gamma\nline-11", (
                f"expected multi-line selection, got {selected_multi!r}"
            )

    _run_with_timeout(_run, timeout=10.0)


def test_textual_chat_sends_its_first_message_once_mounted(monkeypatch):
    sent = []

    async def _run():
        chat = _make_demo_chat(100, 36)
        chat.first_message = "fix the flaky test"
        app = ModulusTerminalApp(chat)
        monkeypatch.setattr(app, "_dispatch_text", lambda text, task=None: sent.append(text))
        async with app.run_test(size=(100, 36)):
            await until(lambda: sent and "> fix the flaky test" in _export_screen_text(app), "the message is sent and shown")
            assert sent == ["fix the flaky test"]
            assert chat.first_message is None
            assert "> fix the flaky test" in _export_screen_text(app)

    asyncio.run(_run())


def test_a_headless_chat_runs_the_app_without_a_terminal(monkeypatch):
    calls = []
    monkeypatch.setattr(ModulusTerminalApp, "run", lambda self, **kw: calls.append(kw) or True)
    chat = _make_demo_chat(100, 36)
    chat.headless = True
    chat.deployment.config.nodes = {}
    chat.run()
    assert calls == [{"headless": True}]


def test_an_approval_shows_the_command_as_code_and_where_it_runs():
    async def _run():
        chat = _make_demo_chat(100, 36)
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
            screen = _export_screen_text(app)
            assert "Run a command" in screen and "code_quick" in screen and "in uirepo" in screen
            assert command in screen and "$ chmod" not in screen
            assert "`" not in screen               # inline code drawn, not typed
            assert "don't ask again for chmod" in screen

    asyncio.run(_run())


@pytest.mark.parametrize("sizes", [
    [(100, 30), (45, 40), (30, 20), (120, 40)],
    [(40, 70), (24, 50), (90, 25)],             # a phone held upright, then a narrower one, then a laptop
    [(w, 30) for w in range(120, 30, -9)],        # a window edge dragged quickly
])
def test_resizing_keeps_one_input_box_and_no_repeated_lines(sizes):
    async def _run():
        chat = _make_demo_chat(100, 30)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=sizes[0]) as pilot:
            for i in range(30):
                app.write_transcript(f"line {i}: an answer long enough to wrap at a phone's width, ending {i * 7919}")
            for size in sizes:
                await pilot.resize_terminal(*size)
                await pilot.pause(0.05)
            await pilot.pause(0.3)
            lines = [line.rstrip() for line in _export_screen_text(app).splitlines()]
            prompts = [line for line in lines if line.startswith("> ")]
            assert len(prompts) == 1, "\n".join(lines)
            texts = [line for line in lines if line.strip() and set(line.strip()) != {"─"}]
            assert max(texts.count(line) for line in texts) <= 1, "\n".join(lines)
            assert all(len(line) <= sizes[-1][0] for line in lines)

    asyncio.run(_run())


@pytest.mark.parametrize("scrolled_back", [False, True])
def test_a_smaller_pane_still_shows_the_end_of_the_transcript_unless_scrolled_back(scrolled_back):
    """Another pane opened beside the chat makes it lower, then narrower: the last answer must stay in sight."""
    async def _run():
        app = ModulusTerminalApp(_make_demo_chat(80, 24))
        async with app.run_test(size=(80, 24)) as pilot:
            for i in range(100):
                app.write_transcript(f"line {i}: an answer long enough to wrap in a narrow pane, ending {i}")
            log = app.query_one("#transcript")
            await at_last_line(log)
            if scrolled_back:
                log.scroll_to(y=20, animate=False)
                await until(lambda: log.scroll_y == 20, "it's scrolled back")
            for size in [(80, 12), (50, 12)]:
                await pilot.resize_terminal(*size)
                await resized(app, *size)
                await until(lambda: ("ending 99" in _export_screen_text(app)) is not scrolled_back
                            and log.is_vertical_scroll_end is not scrolled_back, f"at {size} the transcript is where it was")
                # And it stays there
                await pilot.pause(0.2)
                assert ("ending 99" in _export_screen_text(app)) is not scrolled_back, size
                assert log.is_vertical_scroll_end is not scrolled_back, size

    asyncio.run(_run())


def test_text_in_the_prompt_area_can_be_selected_with_the_mouse_and_copied(monkeypatch):
    """A drag over the prompt selects what it covers (its lines carry offsets), and the copy reaches the system."""
    import subprocess

    from textual.widgets import Static

    copied: list[bytes] = []
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pbcopy" if name == "pbcopy" else None)
    monkeypatch.setattr(subprocess, "run", lambda command, **kw: copied.append(kw.get("input")))
    monkeypatch.delenv("SSH_CONNECTION", raising=False)

    async def _run():
        chat = _make_demo_chat(100, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 36)) as pilot:
            await pilot.pause(0.05)
            chat._draft, chat._cursor = "hello world foo", 15
            app._refresh_bottom()
            await pilot.pause(0.05)
            live = app.query_one("#live-area", Static)
            row = next(y for y in range(live.size.height) if "hello world" in live.render_line(y).text)
            await pilot.mouse_down(live, offset=(2, row))
            await pilot.hover(live, offset=(13, row))
            await pilot.mouse_up(live, offset=(13, row))
            await pilot.pause(0.05)
            assert app.screen.get_selected_text().rstrip() == "hello world"
            app.copy_to_clipboard("hello world")
            assert copied == [b"hello world"]

    asyncio.run(_run())


def test_review_asks_each_hunk_as_a_question_card_in_the_full_screen_chat(monkeypatch):
    """The arrow-key menu reads the terminal itself, which Textual owns: /review asks through the question card."""
    diff = ("--- a/pkg/calc.py\n+++ b/pkg/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n"
            "+    return a + b\n@@ -10,2 +10,2 @@\n def mul(a, b):\n-    return a\n+    return a * b\n")

    async def _run():
        chat = _make_demo_chat(120, 36)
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
                    if "Hunk" in _export_screen_text(app):
                        break
                assert "Hunk" in _export_screen_text(app)
                await pilot.press(key)          # a number answers the card at once
                await pilot.pause(0.1)
            for _ in range(40):
                if reverted:
                    break
                await pilot.pause(0.05)
        assert len(reverted) == 1 and "return a * b" in reverted[0] and "return a + b" not in reverted[0]

    _run_with_timeout(_run)


RESIZE_APP = """
import sys
from textual.app import App
from modulus.core.resources.runtime.terminal.textual_app import CellMouseDriver


class SizeApp(App):
    def get_driver_class(self):
        return CellMouseDriver

    def on_resize(self, event):
        with open(sys.argv[1], "a") as out:
            out.write(f"{event.size.width}x{event.size.height}\\n")


SizeApp().run()
"""


@pytest.mark.slow
@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="needs a pseudo-terminal")
def test_the_full_screen_chat_follows_a_resize_in_a_terminal_that_supports_in_band_resizes(tmp_path):
    """Rex, Ghostty and kitty answer Textual's in-band resize query; a pane moved to a phone must still reflow."""
    import fcntl
    import os
    import pty
    import select
    import signal
    import struct
    import sys
    import termios

    script = tmp_path / "size_app.py"
    script.write_text(RESIZE_APP)
    sizes = tmp_path / "sizes.txt"
    pid, fd = pty.fork()
    if pid == 0:
        # COLUMNS and LINES (CI sets them) would stand in for the terminal's real size
        env = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "LINES")}
        os.execve(sys.executable, [sys.executable, str(script), str(sizes)], env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    try:
        answered = resized = False
        deadline = time.monotonic() + 20
        seen = b""
        while time.monotonic() < deadline:
            if select.select([fd], [], [], 0.05)[0]:
                try:
                    seen += os.read(fd, 65536)
                except OSError:
                    break
            if not answered and b"\x1b[?2048$p" in seen:
                # Supported, not yet enabled: what such a terminal answers
                os.write(fd, b"\x1b[?2048;2$y")
                answered, answered_at = True, time.monotonic()
            if answered and not resized and time.monotonic() - answered_at > 1.0:
                fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 45, 49, 0, 0))
                resized = True
            if resized and sizes.exists() and "49x45" in sizes.read_text():
                break
        assert answered, "the app never asked whether the terminal supports in-band resizes"
        assert "49x45" in (sizes.read_text() if sizes.exists() else ""), sizes.read_text() if sizes.exists() else ""
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        os.close(fd)
