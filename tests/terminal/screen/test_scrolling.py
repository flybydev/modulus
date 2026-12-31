# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The mouse in the full-screen chat: the wheel, and text selected and copied."""
import asyncio

import pytest

from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.tui import at_last_line, make_demo_chat, run_with_timeout, until

pytestmark = pytest.mark.slow


def test_textual_btw_wheel_routing():
    """The wheel scrolls the /btw box over its rows and the transcript elsewhere."""
    from textual import events
    from textual.widgets import RichLog, Static

    async def _run():
        chat = make_demo_chat(100, 36)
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

            async def wheel(screen_y: int, turned: type[events.MouseEvent] = events.MouseScrollDown) -> None:
                # Dispatch like a terminal wheel report: the screen finds the widget under the cell.
                app.screen._forward_event(
                    turned(None, 2, screen_y, 0, 1, 0, False, False, False, 2, screen_y)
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
            await wheel(live.region.bottom - 2, events.MouseScrollUp)
            assert scroll() == 0
            assert log.scroll_y == before

            # Over the transcript (above the box) the transcript scrolls and the box stays.
            top = live.region.bottom - layout["rows"] - 1
            box = scroll()
            await wheel(top)
            assert log.scroll_y > before
            assert scroll() == box

    run_with_timeout(_run)


def test_textual_mouse_scroll_scrolls_transcript_not_history():
    """Mouse wheel events scroll #transcript (even over the bottom dock) and never browse chat history."""
    async def _run():
        chat = make_demo_chat(120, 24)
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
            # The terminal has a scrollbar of its own
            assert log.styles.scrollbar_size_vertical == 0 and log.styles.scrollbar_size_horizontal == 0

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

    run_with_timeout(_run, timeout=10.0)


def test_textual_transcript_text_selection_and_copy():
    """Dragging across #transcript selects text (including when scrolled) and Ctrl+C copies it."""
    from textual.widgets import RichLog

    async def _run():
        chat = make_demo_chat(100, 24)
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

    run_with_timeout(_run, timeout=10.0)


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
        chat = make_demo_chat(100, 36)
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
