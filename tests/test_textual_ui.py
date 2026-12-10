# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Textual UI & visual regression tests for ModulusTerminalApp and DashboardScreen."""
from __future__ import annotations

import asyncio
import pathlib
import threading
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

from modulus.core.resources.runtime.dashboard import DashboardState
from modulus.core.resources.runtime.dashboard.textual_screen import DashboardApp, DashboardScreen
from modulus.core.resources.runtime.terminal import Activity, TerminalChat
from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp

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


@pytest.mark.parametrize("size", [(80, 24), (120, 36), (160, 45)])
def test_textual_chat_banner_and_idle_chrome_match_baseline(size):
    w, h = size

    async def _run():
        chat = _make_demo_chat(w, h)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=size) as pilot:
            await pilot.pause(0.1)
            screen_txt = _export_screen_text(app)
            assert "Modulus Code" in screen_txt
            assert "deployment coder" in screen_txt
            assert "claude-sonnet-4-6" in screen_txt
            assert "/help for commands" in screen_txt
            assert ">" in screen_txt
            assert "enter sends" in screen_txt

            # Type text and verify it appears in the docked input chrome
            await pilot.press("h", "i")
            await pilot.pause(0.05)
            screen_txt2 = _export_screen_text(app)
            assert "> hi" in screen_txt2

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

            # Open /parallel task view
            chat._parallel_runs[1] = {
                "id": 1,
                "prompt": "refactor parser",
                "status": "running",
                "started": 0.0,
                "finished": None,
                "tools": 2,
                "history": ["  Read parser.py"],
                "doing": "Running pytest",
            }
            chat._selected_parallel = 1
            chat._viewing_parallel = 1
            app._refresh_bottom()
            await pilot.pause(0.05)
            ptxt = _export_screen_text(app)
            assert "refactor parser" in ptxt
            assert "Running pytest" in ptxt
            assert "parallel tasks:" in ptxt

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
            chat._parallel_runs[1] = {
                "id": 1,
                "prompt": "refactor parser",
                "status": "running",
                "started": 0.0,
                "finished": None,
                "tools": 2,
                "history": ["  Read parser.py"],
                "doing": "Running pytest",
            }
            chat._selected_parallel = 1
            chat._viewing_parallel = 1
            app._refresh_bottom()
            await pilot.resize_terminal(90, 28)
            await pilot.pause(0.08)
            txt = _export_screen_text(app)
            assert "refactor parser" in txt
            chat._viewing_parallel = None
            chat._selected_parallel = None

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
            await pilot.pause(0.1)
            txt = _export_screen_text(app)
            assert "file_39.py" in txt or "checked 39" in txt

    _run_with_timeout(_run, timeout=10.0)


def test_textual_idle_enter_with_parallel_selected_and_slash_autocomplete_no_deadlock():
    """Pressing Enter while idle with a parallel task selected or slash autocomplete open must not deadlock on _input_lock."""
    async def _run():
        chat = _make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)

            # 1. Parallel task selected, empty draft -> Enter opens parallel view without deadlocking
            chat._parallel_runs[1] = {
                "id": 1,
                "prompt": "audit locks",
                "status": "running",
                "started": 0.0,
                "finished": None,
                "tools": 1,
                "history": ["  Read textual_app.py"],
                "doing": "Checking locks",
            }
            chat._selected_parallel = 1
            chat._viewing_parallel = None
            app._refresh_bottom()
            await pilot.pause(0.05)

            await pilot.press("enter")
            await pilot.pause(0.05)
            assert chat._viewing_parallel == 1
            txt = _export_screen_text(app)
            assert "audit locks" in txt

            # Close parallel view
            chat._viewing_parallel = None
            chat._selected_parallel = None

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


def test_textual_hides_internal_scrollbar_and_disables_mouse(monkeypatch):
    """#transcript hides Textual's scrollbar (avoiding double scrollbars) and run() passes mouse=False."""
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
    assert seen["kwargs"].get("mouse") is False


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
            for ch in "first message":
                await pilot.press(ch)
            await pilot.press("enter")
            await pilot.pause(0.05)

            for ch in "second message":
                await pilot.press(ch)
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
