# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The full-screen chat and the dashboard at any size, and when the size changes."""
import asyncio
import pathlib
import sys
import time

import pytest

from modulus.terminal.dashboard.textual_screen import DashboardScreen
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.python_process import python_command, python_env
from tests.support.tui import at_last_line, make_demo_chat, resized, run_with_timeout, screen_text, until

pytestmark = pytest.mark.slow


def test_textual_chat_resizes_banner_and_has_no_horizontal_scrollbar():
    """Shrinking and growing the terminal must reflow the top banner box and never show a horizontal scrollbar."""
    async def _run():
        chat = make_demo_chat(140, 40)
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
                await until(lambda: "╮" in screen_text(app), f"the banner's top is shown at {target_w}x{target_h}")
                await pilot.pause(0.1)
                txt = screen_text(app)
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

    run_with_timeout(_run)


def test_textual_resize_across_all_screens():
    """Resizing works cleanly across /btw, /parallel, ask_user, and /dashboard."""
    async def _run():
        chat = make_demo_chat(120, 36)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause(0.05)

            # 1. /btw open + resize
            chat._view.open_btw(1, "what port?")
            chat._view.update_btw(1, status="done", answer="Port 8000.")
            app._refresh_bottom()
            await pilot.resize_terminal(70, 24)
            await pilot.pause(0.08)
            txt = screen_text(app)
            assert "what port?" in txt and "Port 8000." in txt and "esc to dismiss" in txt
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert "what port?" not in screen_text(app)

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
            txt = screen_text(app)
            assert "refactor parser" in txt and "Running pytest" in txt and "tasks:" in txt
            app.focus_task(1)
            chat._selected_task = None

            # 3. ask_user panel + resize
            import threading
            asked = {"question": "Proceed with deploy?", "choices": ["yes", "no"], "answer": None, "done": threading.Event()}
            app.request_user_answer(asked)
            await pilot.resize_terminal(75, 24)
            await pilot.pause(0.08)
            txt = screen_text(app)
            assert "Proceed with deploy?" in txt
            await pilot.press("1", "enter")
            await pilot.pause(0.05)
            assert asked["done"].is_set() and asked["answer"] == "yes"

            # 4. /dashboard + resize
            app.open_dashboard()
            await pilot.pause(0.1)
            assert isinstance(app.screen, DashboardScreen)
            await pilot.resize_terminal(80, 24)
            await pilot.pause(0.1)
            txt = screen_text(app)
            assert "Modulus Dashboard" in txt
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, DashboardScreen)
            assert "Modulus Code" in screen_text(app)

    run_with_timeout(_run)


@pytest.mark.parametrize("sizes", [
    [(100, 30), (45, 40), (30, 20), (120, 40)],
    [(40, 70), (24, 50), (90, 25)],             # a phone held upright, then a narrower one, then a laptop
    [(w, 30) for w in range(120, 30, -9)],        # a window edge dragged quickly
])
def test_resizing_keeps_one_input_box_and_no_repeated_lines(sizes):
    async def _run():
        chat = make_demo_chat(100, 30)
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=sizes[0]) as pilot:
            for i in range(30):
                app.write_transcript(f"line {i}: an answer long enough to wrap at a phone's width, ending {i * 7919}")
            for size in sizes:
                await pilot.resize_terminal(*size)
                await pilot.pause(0.05)
            await pilot.pause(0.3)
            lines = [line.rstrip() for line in screen_text(app).splitlines()]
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
        app = ModulusTerminalApp(make_demo_chat(80, 24))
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
                await until(lambda: ("ending 99" in screen_text(app)) is not scrolled_back
                            and log.is_vertical_scroll_end is not scrolled_back, f"at {size} the transcript is where it was")
                # And it stays there
                await pilot.pause(0.2)
                assert ("ending 99" in screen_text(app)) is not scrolled_back, size
                assert log.is_vertical_scroll_end is not scrolled_back, size

    asyncio.run(_run())


RESIZE_APP = """
import sys
from textual.app import App
from modulus.terminal.screen.textual_app import CellMouseDriver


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
    import termios

    script = tmp_path / "size_app.py"
    script.write_text(RESIZE_APP)
    sizes = tmp_path / "sizes.txt"
    pid, fd = pty.fork()
    if pid == 0:
        # COLUMNS and LINES (CI sets them) would stand in for the terminal's real size
        env = python_env({k: v for k, v in os.environ.items() if k not in ("COLUMNS", "LINES")})
        os.execve(sys.executable, python_command(str(script), str(sizes)), env)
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
