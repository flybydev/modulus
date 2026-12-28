# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import asyncio
import io
import time
from collections.abc import Callable
from types import SimpleNamespace

from rich.console import Console
from textual import events
from textual.keys import _character_to_key

from modulus.core.resources.runtime.terminal import TerminalChat


async def until(condition: Callable[[], object], what: str, timeout: float = 10.0) -> None:
    """Let a Textual app under test run until `condition` holds, however long this machine takes for it."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"not within {timeout:g}s: {what}"
        await asyncio.sleep(0.005)


async def at_last_line(log) -> None:
    """
    Wait until a transcript that was written to is at its last line, and stays there. Each line written scrolls to the end
    once more after a refresh, which undoes a scroll the test does before that.
    """
    await until(lambda: log.max_scroll_y > 0 and log.is_vertical_scroll_end, "the transcript is at its last line")
    await log.wait_for_refresh()
    await until(lambda: log.is_vertical_scroll_end, "the transcript is still at its last line")


async def resized(app, width: int, height: int) -> None:
    """Wait until a ModulusTerminalApp has the size it was given, with the transcript drawn again for a new width."""
    log = app.query_one("#transcript")
    await until(lambda: app.size == (width, height) and app._last_reflow_width == width and log.size.width == width
                and log.size.height < height, f"the app is {width}x{height}")
    await log.wait_for_refresh()


async def type_text(app, text: str) -> None:
    """
    Type `text` at the end of a ModulusTerminalApp's draft. The keys go through the driver, as `pilot.press` sends them,
    but one after the other as from a fast typist: it waits for the app to go idle after each, a tenth of a second.
    """
    expected = app.chat._draft + text
    for character in text:
        key = events.Key(character if character.isalnum() else _character_to_key(character), character)
        key.set_sender(app)
        app._driver.send_message(key)
    await until(lambda: app.chat._draft == expected, f"{text!r} is in the draft")


def _chat(memories=None, deployment_name="coder", session_id="sess1"):
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, color_system=None)
    deployment = SimpleNamespace(name=deployment_name, memories=memories or {}, config=SimpleNamespace(nodes={}))
    chat = TerminalChat(SimpleNamespace(deployment=deployment), "chat", session_id=session_id, console=console)
    return chat, buf


def _render_activity_to_text(activity) -> str:
    buf = io.StringIO()
    c = Console(file=buf, force_terminal=False, color_system=None, width=100)
    c.print(activity._render())
    return buf.getvalue()


def _get_kb_handlers(chat):
    import pytest
    pytest.importorskip("prompt_toolkit")
    session = chat._prompt_session()
    assert session is not None
    handlers = {}
    for binding in session.key_bindings.bindings:
        key_tuple = tuple(getattr(k, "value", k) for k in binding.keys)
        handlers[key_tuple] = binding.handler
    return handlers
