# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import asyncio
import io
import os
import pathlib
import queue
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console
from textual import events
from textual.keys import _character_to_key

from modulus.terminal import TerminalChat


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


class FakeConn:
    def __init__(self, snapshot: dict[str, Any]) -> None:
        self.snapshot = snapshot
        self.inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self.inputs: list[tuple[int, str]] = []
        self.answers: list[tuple[str, str]] = []
        self.closed = False

    def messages(self):
        while True:
            msg = self.inbox.get()
            if msg is None:
                return
            yield msg

    def send_input(self, task_id: int, text: str) -> None:
        self.inputs.append((task_id, text))

    def answer(self, qid: str, text: str) -> None:
        self.answers.append((qid, text))

    def close(self) -> None:
        self.closed = True
        self.inbox.put(None)


def attach_snapshot(questions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "session_id": "sess-1", "folder": "/work/demo", "focused": 1,
        "tasks": [{"id": 1, "status": "running", "title": "fix the bug"}],
        "transcripts": {"1": ["> fix the bug", "working on it"]},
        "questions": questions or [],
    }


def screen_text(app) -> str:
    """Capture the current Textual compositor screen as plain text lines."""
    with open(os.devnull, "w", encoding="utf-8") as devnull:
        c = Console(width=app.size.width, height=app.size.height, record=True, force_terminal=True, file=devnull)
        c.print(app.screen._compositor)
    return c.export_text()


def make_demo_chat(width: int = 120, height: int = 36) -> TerminalChat:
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


def run_with_timeout(coro_fn, timeout: float = 15.0) -> None:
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
