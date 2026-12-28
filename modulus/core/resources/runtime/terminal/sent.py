# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The messages other sessions and programs sent to this chat, from when they're kept (modulus/core/messages.py) until the
turn that got them has ended.

One that waits is a SentText in its task's queue, with the id of its file. Taken off the queue it's the task's `taken`,
until the request or command that handles it claims it; then it's in the task's `handling`, and settled when that ends. A
chat that quits in the middle settles nothing: the next one with the same session takes it up again (`restore`).
"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Iterator
from typing import Any

from rich.text import Text

from modulus.core import messages, scope
from modulus.core.messages import DONE, DROPPED, QUEUED, Message
from modulus.core.resources.runtime.terminal.formatting import clip
from modulus.core.resources.runtime.terminal.task import Task, _TaskConsole
from modulus.core.session_bus import format_session_message

# A message whose turns were cut off this often may be what ends the session: it isn't given again
MAX_TRIES = 3
STARTED_BEFORE = ("\n\n(This message may have been started before: the session ended while it was being handled. Look at "
                  "what is done already before you go on with it.)")


class SentText(str):
    """A message from outside the chat that waits in a task's queue."""

    # Names its file, or "" when it isn't kept
    message_id: str = ""


class AttachedText(SentText):
    """Input that came from an attached viewer or a program; the transcript line says so."""


def with_id(text: SentText, message_id: str) -> SentText:
    text.message_id = message_id
    return text


class SentMessages:
    def __init__(self, chat: Any) -> None:
        self.chat = chat
        self._warned = False
        # The messages whose command runs now: they're over with it, and stay with their session when it is /new
        self._commands: set[str] = set()
        # All that came in here or were taken up again: this process has them, wherever they are between two steps
        self._got: set[str] = set()
        # Of a restored session: the messages that wait for the run which has them to be resumed
        self._with_run: dict[str, list[str]] = {}

    def _try(self, do: Any, *args: Any) -> Any:
        """A message is handled also when the disk is full: only its file is behind then."""
        try:
            return do(*args)
        except (OSError, ValueError) as exc:
            if not self._warned:
                self._warned = True
                print(f"[modulus] warning: how messages to this session stand couldn't be saved, so one may be given again "
                      f"after a restart: {exc}", file=sys.stderr)
            return None

    # ---------- a message comes in ----------

    def known(self, message_id: str, sender: str) -> dict[str, Any] | None:
        """The reply to a message that was sent before, or None for a new one. ValueError when the id is another's."""
        found = messages.find(self.chat.session_id, message_id) if message_id else None
        return self._duplicate(found, sender) if found is not None else None

    def _duplicate(self, found: Message, sender: str) -> dict[str, Any]:
        if str(found.sender.get("session") or "") != sender:
            raise ValueError(f"message id {found.id} is already used by another sender")
        # It can have gone along to another session
        return {**messages.status(self.chat.session_id, found.id), "duplicate": True}

    def keep(self, message_id: str, kind: str, task_id: int, text: str, sender: dict[str, Any]
             ) -> tuple[str, dict[str, Any] | None]:
        """
        Keep a message on disk, before its sender is told that it's taken: its id, and the reply when the same one came
        in at the same moment. ValueError when it can't be written. A chat without a session bus keeps nothing.
        """
        if self.chat._attach_bus() is None:
            return "", None
        who = {k: sender[k] for k in ("session", "task") if sender.get(k)}
        message = Message(message_id or messages.new_id(), kind, task_id, text, who)
        try:
            # Not while /new gives the queue to another session
            with self.chat._input_lock:
                there = messages.keep(self.chat.session_id, message)
                if there is None:
                    self._got.add(message.id)
        except OSError as exc:
            raise ValueError(f"the message can't be kept on disk, so it wasn't taken: {exc}") from exc
        return message.id, self._duplicate(there, str(who.get("session") or "")) if there is not None else None

    # ---------- a turn has it ----------

    def take(self, task: Task, text: str) -> None:
        """It's off the queue, and handled next (caller holds _input_lock)."""
        task.taken = text if isinstance(text, SentText) and text.message_id else None

    def _claim(self, task: Task, text: str) -> str:
        """The id of the message that `text` is, when it's the one that was taken off the queue."""
        with self.chat._input_lock:
            taken = task.taken
            if taken is None or self.chat._pastes.expand(taken).strip() != text.strip():
                return ""
            task.taken = None
            return taken.message_id

    def begins(self, task: Task, text: str) -> None:
        """A request begins with `text`. The message it is counts as started once the request has a run."""
        with self.chat._input_lock:
            if message_id := self._claim(task, text):
                task.handling.append((self.chat.session_id, message_id))

    def runs(self, task: Task, run: str) -> None:
        with self.chat._input_lock:
            for session, message_id in task.handling:
                self._try(messages.start, session, message_id, run)

    def joins(self, task: Task, text: str) -> None:
        """The request that's running takes in a message on the way."""
        if isinstance(text, SentText) and text.message_id:
            session = self.chat.session_id
            self._try(messages.start, session, text.message_id, str(getattr(task.event, "id", "") or ""), True)
            task.handling.append((session, text.message_id))

    def ended(self, task: Task, state: str = DONE, why: str = "") -> None:
        """The task's request is over, however it went. One that's cut off because the chat quits isn't."""
        with self.chat._input_lock:
            handled, task.handling = task.handling, []
            if self.quitting():
                return
            for session, message_id in handled:
                self._try(messages.settle, session, message_id, state, why)

    def quitting(self) -> bool:
        """Whether the chat is on its way out: what is queued then is for the next one with the same session."""
        return self.chat._outcomes_over or bool(getattr(self.chat._textual_app, "_user_quit", False))

    @contextlib.contextmanager
    def command(self, task: Task | None, text: str) -> Iterator[None]:
        """Around a command. One that a message brought is over with it, and never repeated."""
        message_id = self._claim(task, text) if task is not None and text.startswith("/") else ""
        with self.at_once(message_id):
            yield

    @contextlib.contextmanager
    def at_once(self, message_id: str) -> Iterator[None]:
        session = self.chat.session_id      # /new changes it
        if message_id:
            self._commands.add(message_id)
            self._try(messages.start, session, message_id)
        try:
            yield
        finally:
            if message_id:
                self._try(messages.settle, session, message_id)
                self._commands.discard(message_id)

    def drop(self, text: str, why: str) -> None:
        """A message is off the queue, and won't run."""
        if isinstance(text, SentText) and text.message_id:
            self._try(messages.settle, self.chat.session_id, text.message_id, DROPPED, why)

    def dismissed(self, task: Task) -> None:
        for text in task.queued:
            self.drop(text, "its task was dismissed")

    # ---------- another session, or the same one again ----------

    def move(self, session: str, to: str) -> None:
        """The chat goes on as another session, with what is queued or runs (caller holds _input_lock)."""
        self._try(messages.move, session, to, frozenset(self._commands))
        for task in self.chat.tasks.tasks.values():
            task.handling = [(to if at == session else at, message_id) for at, message_id in task.handling]

    def restore(self, latest: dict[str, Any], resumed: tuple[str, ...]) -> None:
        """
        Take up what an earlier process of this session left, before its runs are resumed: `latest` has the last run of
        each task's conversation, and those with a status in `resumed` go on.
        """
        if os.environ.get("MODULUS_DISABLE_SESSION_BUS"):
            return
        with self.chat._input_lock:
            tasks = self.chat.tasks.tasks
            self._with_run.clear()
            for message in self._try(messages.unsettled, self.chat.session_id) or []:
                # /sessions restores while the chat goes on
                if message.id not in self._got:
                    self._restore(tasks.get(message.task) or tasks[min(tasks)], message, latest, resumed)

    def resumes(self, task: Task, run: str) -> None:
        """A restored run goes on, and is what handles its messages (caller holds _input_lock)."""
        with_run = self._with_run.pop(run, [])
        self._got.update(with_run)
        task.handling += [(self.chat.session_id, message_id) for message_id in with_run]

    def _restore(self, task: Task, message: Message, latest: dict[str, Any], resumed: tuple[str, ...]) -> None:
        session, text = self.chat.session_id, message.text
        started = message.state != QUEUED
        if started:
            if text.startswith("/"):
                self._drop(task, message, "the session ended while it ran, and a command isn't repeated")
                return
            run = self._run(message.run)
            if run is not None and not message.joined:
                # The run has the message: giving it again while that goes on, or can, would run it twice
                if run.status in ("done", "waiting"):
                    # The turn ended with it. A waiting run goes on by itself, once it has its answer, lock or budget
                    self._try(messages.settle, session, message.id)
                    return
                if run.status not in resumed:
                    return      # another process runs it now; once that is gone, it's "interrupted"
                last = latest.get(task.session_id)
                if last is not None and last.id == run.id:
                    self._with_run.setdefault(run.id, []).append(message.id)
                    return
            if message.tries >= MAX_TRIES:
                self._drop(task, message, f"the session ended {message.tries} times while it was being handled")
                return
            if not self._try(messages.queue_again, session, message.id):
                return
        self._got.add(message.id)
        who = str(message.sender.get("session") or "")
        again = STARTED_BEFORE if started else ""
        if message.type == "message":
            task.queued.append(with_id(SentText(format_session_message(message.sender, text) + again), message.id))
            return
        if (who or self.chat.reports_to) and scope.split(text)[0]:
            self._drop(task, message, "@scope is only the person's to give")
            return
        waits = with_id(AttachedText(text + again), message.id)
        command = text.split()[0].lower() if text.startswith("/") else ""
        if who and who != self.chat.reports_to and command in ("", "/parallel"):
            self.chat._from_agents.append(str(waits)[len(command):].strip())
        task.queued.append(waits)
        if self.chat.reports_to:
            task.sent.append(waits)

    def _run(self, run: str) -> Any:
        store = getattr(self.chat.deployment, "run_store", None)
        return store.get(run) if store is not None and run else None

    def _drop(self, task: Task, message: Message, why: str) -> None:
        self._try(messages.settle, self.chat.session_id, message.id, DROPPED, why)
        told = f'The message "{clip(" ".join(message.text.split()), 200)}" won\'t run: {why}.'
        _TaskConsole(self.chat, task).print(Text(f"  {told}", style="yellow"))
        self.chat._push(task, told)
