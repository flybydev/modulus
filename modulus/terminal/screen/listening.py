# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Who gets the person's next message, for the status line of a flow that hands them to different agents. The flow's
terminal.chat node names the function that says so (`listening`): it's called with the task's session id and whether a
request of the task is running, and returns a name, or "" for nothing to show. Also the plan of each task when no request
of it is running (plan.py), from the function the node names as `plan`, called with the task's session id.

The answers can change without a request (a worker session closes) and may read files, so a thread asks every
POLL_SECONDS, and at once when a request starts or ends. Drawing only reads what it last said.
"""

from __future__ import annotations

import os
import sys
import threading
from typing import Any

from modulus.core.sessions.bus import with_session_context
from modulus.terminal.commands import settings_commands
from modulus.terminal.screen.plan import as_plan

POLL_SECONDS = 2.0


class Listening:
    def __init__(self, chat: Any) -> None:
        self.chat = chat
        # By task id
        self.names: dict[int, str] = {}
        # By session id, so that a new conversation has none at once
        self.plans: dict[str, dict[str, Any]] = {}
        self._warned: set[str] = set()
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
            for hook in ("listening", "plan"):
                try:
                    self._look(hook)
                except Exception as exc:
                    setattr(self, "plans" if hook == "plan" else "names", {})
                    if hook not in self._warned:
                        self._warned.add(hook)
                        print(f"[modulus] warning: the chat's `{hook}` function failed, and is tried again: {exc}",
                              file=sys.stderr)
            self._wake.wait(POLL_SECONDS)
            self._wake.clear()

    def _look(self, hook: str) -> None:
        ask = self.chat._hook(hook)
        if ask is None:
            return
        with self.chat._input_lock:
            session, conversation = self.chat.session_id, self.chat.conversation
            tasks = [(t.id, t.session_id, t.status in ("running", "waiting")) for t in self.chat.tasks.tasks.values()]
        folder, now, plans = os.environ.get("MODULUS_CWD") or os.getcwd(), {}, {}
        for tid, task_session, running in tasks:
            with with_session_context(session, tid, folder, conversation):
                if hook == "plan":
                    plans[task_session] = as_plan(ask(task_session))
                elif name := str(ask(task_session, running) or ""):
                    now[tid] = name
        if hook == "plan":
            self.plans = plans
        elif now != self.names:
            self.names = now
            self.chat._publish_tasks()


def start(chat: Any) -> Listening | None:
    """Start asking, when the chat's flow says who listens, or keeps a plan."""
    node = settings_commands.chat_node_settings(chat)
    if not (node.get("listening") or node.get("plan")):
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
