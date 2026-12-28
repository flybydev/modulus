# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Who gets the person's next message, for the status line of a flow that hands them to different agents. The flow's
terminal.chat node names the function that says so (`listening`): it's called with the task's session id and whether a
request of the task is running, and returns a name, or "" for nothing to show.

The answer can change without a request (a worker session closes) and may read files, so a thread asks every
POLL_SECONDS, and at once when a request starts or ends. Drawing only reads what it last said.
"""

from __future__ import annotations

import os
import sys
import threading
from typing import Any

from modulus.core.resources.runtime.terminal import settings_commands
from modulus.core.session_bus import with_session_context

POLL_SECONDS = 2.0


class Listening:
    def __init__(self, chat: Any) -> None:
        self.chat = chat
        # By task id
        self.names: dict[int, str] = {}
        self._warned = False
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, name="modulus-listening", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        self._wake.set()
        self._thread.join(timeout=2.0)

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                self._look()
            except Exception as exc:
                self.names = {}
                if not self._warned:
                    self._warned = True
                    print(f"[modulus] warning: the chat's `listening` function failed, and is tried again: {exc}",
                          file=sys.stderr)
            self._wake.wait(POLL_SECONDS)
            self._wake.clear()

    def _look(self) -> None:
        ask = self.chat._hook("listening")
        if ask is None:
            return
        with self.chat._input_lock:
            session, conversation = self.chat.session_id, self.chat.conversation
            tasks = [(t.id, t.session_id, t.status in ("running", "waiting")) for t in self.chat.tasks.tasks.values()]
        folder, now = os.environ.get("MODULUS_CWD") or os.getcwd(), {}
        for tid, task_session, running in tasks:
            with with_session_context(session, tid, folder, conversation):
                name = str(ask(task_session, running) or "")
            if name:
                now[tid] = name
        if now != self.names:
            self.names = now
            self.chat._publish_tasks()


def start(chat: Any) -> Listening | None:
    """Start asking, when the chat's flow says who listens."""
    if not settings_commands._chat_node(chat).get("listening"):
        return None
    listening = Listening(chat)
    listening.start()
    return listening


def name(chat: Any, task_id: int) -> str:
    """Who gets the next message of a task, as last heard; "" when there's nothing to show."""
    listening = getattr(chat, "listening", None)
    return listening.names.get(task_id, "") if listening is not None else ""


def status_text(chat: Any) -> str | None:
    """What the line under the prompt starts with: who listens to the focused task, and the chat's mode."""
    parts = [name(chat, chat.tasks.focused), settings_commands.mode_text(chat)]
    return " · ".join(part for part in parts if part) or None
