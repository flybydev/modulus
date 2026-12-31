# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the tests of a task's shells and monitors share, in tests/core and tests/terminal."""

import asyncio
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from modulus.core.resources.inbox import TaskInbox
from modulus.core.sessions.bus import AttachConnection
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.sessions import make_chat
from tests.support.tool_parts import shell as module


@pytest.fixture
def shell(tmp_path, monkeypatch) -> Iterator[Any]:
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setattr(module, "_approve", lambda _command: None)
    yield module
    module.stop_all()


@pytest.fixture
def inbox() -> Iterator[TaskInbox]:
    box = TaskInbox(lambda _text: None)
    yield box
    box.cancel_all(close=True)


@pytest.fixture
def live_home(monkeypatch) -> Iterator[Path]:
    """A home short enough for session sockets, with the session bus on."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="mbg-") as folder:
        monkeypatch.setenv("MODULUS_HOME", folder)
        monkeypatch.setenv("MODULUS_CWD", folder)
        monkeypatch.delenv("MODULUS_DISABLE_SESSION_BUS", raising=False)
        monkeypatch.delenv("REX_BLOCK", raising=False)
        yield Path(folder)


def in_a_chat(scenario: Callable[[Any, Any], Any], chat=None) -> None:
    """Run scenario(chat, app) with the terminal app open."""
    chat = chat or make_chat()

    async def run() -> None:
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat._ensure_task_inbox(chat.tasks.current)
            await scenario(chat, app)

    asyncio.run(run())


def collect(conn: AttachConnection, got: list[dict[str, Any]]) -> None:
    """Add each message to `got` as it arrives, until the connection closes."""
    for message in conn.messages():
        got.append(message)
