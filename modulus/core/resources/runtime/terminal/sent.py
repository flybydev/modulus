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
import threading
from collections.abc import Callable, Iterator, Sequence
from typing import Any, TypeGuard

from rich.text import Text

from modulus.core import brief, messages, scope
from modulus.core.addresses import Claim
from modulus.core.brief import Brief
from modulus.core.messages import DONE, DROPPED, IDLE, MOVED, NEXT, NOW, QUEUED, STARTED, WITHDRAWN, Message
from modulus.core.resources.inbox import is_automatic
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
    # When it has its turn (messages.PRIORITIES), or ""
    priority: str = ""
    # A request of the person's own, not one an agent sent
    by_person: bool = False
    # The brief it came with, or None
    brief: Brief | None = None


class AttachedText(SentText):
    """Input that came from an attached viewer or a program; the transcript line says so."""


def with_id(text: SentText, message_id: str, priority: str = "", by_person: bool = False, brief: Brief | None = None
            ) -> SentText:
    text.message_id, text.priority, text.by_person, text.brief = message_id, priority, by_person, brief
    return text


def priority_of(text: str) -> str:
    return text.priority if isinstance(text, SentText) else ""


def is_note(text: str) -> TypeGuard[SentText]:
    """Whether it's from another session's agent and for the running request, which gets it with its tool results."""
    return isinstance(text, SentText) and not isinstance(text, AttachedText) and text.priority in (NOW, "")


def _the_persons(text: str) -> bool:
    return text.by_person if isinstance(text, SentText) else not is_automatic(text)


def next_index(queued: Sequence[str]) -> int:
    """Which of a task's queued messages has its turn next: an idle one only when nothing else waits."""
    return next((i for i, text in enumerate(queued) if priority_of(text) != IDLE), 0)


def put(task: Task, text: str) -> int:
    """
    Queue a message in a task (caller holds _input_lock), and say how many have their turn before it. A `next` one goes
    behind the last request the person queued, and moves none of theirs.
    """
    queued, at = task.queued, len(task.queued)
    if priority_of(text) in (NOW, NEXT):
        at = max((i + 1 for i, one in enumerate(queued) if _the_persons(one) and priority_of(one) != IDLE), default=0)
        while at < len(queued) and priority_of(queued[at]) in (NOW, NEXT):
            at += 1
    queued.insert(at, text)
    if task.selected_queued is not None and at <= task.selected_queued:
        task.selected_queued += 1
    if priority_of(text) == IDLE:
        return len(queued) - 1
    return sum(priority_of(one) != IDLE for one in list(queued)[:at])


def gave_up(run: Any) -> bool:
    """Whether a run was cut off as often as it's started: resuming it may be what ends the session."""
    return run.status == "interrupted" and int(run.data.get("restarts") or 0) + 1 >= MAX_TRIES


def take_off(chat: Any, task: Task, at: int) -> str:
    """
    Take a message out of a task's queue (caller holds _input_lock). The one the person has selected there stays selected,
    and when it's this one, they're back in the input box, with what they changed in it.
    """
    text = task.queued[at]
    del task.queued[at]
    selected = task.selected_queued
    if selected is not None and at < selected:
        task.selected_queued = selected - 1
    elif selected == at:
        task.selected_queued = None
        if task.id == chat.tasks.focused and chat._draft.strip() == text.strip():
            chat._draft, chat._saved_draft = chat._saved_draft, ""
    return text


class SentMessages:
    def __init__(self, chat: Any) -> None:
        self.chat = chat
        self._warned = False
        # The messages whose command runs now: they're over with it, and stay with their session when it is /new
        self._commands: set[str] = set()
        # The one of them that runs on this thread: tasks run theirs at the same time
        self._here = threading.local()
        # All that came in here or were taken up again: this process has them, wherever they are between two steps
        self._got: set[str] = set()
        # Of a restored session: the messages that wait for the run which has them to be resumed
        self._with_run: dict[str, list[str]] = {}
        # By task, the notes its model was sent and hasn't replied to: they still wait, but it's too late to withdraw them
        self._shown: dict[int, set[str]] = {}
        # The addresses that messages for this chat couldn't be moved from yet (a full disk), and its hold on each
        # (addressing.py), so that no other chat takes them up
        self.behind: dict[str, Claim | None] = {}
        # What the person is to be told of them, once nothing holds the lock
        self.trouble: list[str] = []

    def _at(self, message_id: str, session: str = "") -> str:
        """The address where a message's file is: `session` or the chat's own, or one that it couldn't be moved from yet."""
        session = session or self.chat.session_id
        for one in (session, *self.behind) if self.behind else ():
            found = self._try(messages.find, one, message_id)
            if found is not None and found.state != MOVED:
                return one
        return session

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
        found = messages.find(self._at(message_id), message_id) if message_id else None
        return self._duplicate(found, sender) if found is not None else None

    def _duplicate(self, found: Message, sender: str) -> dict[str, Any]:
        if str(found.sender.get("session") or "") != sender:
            raise ValueError(f"message id {found.id} is already used by another sender")
        # It can have gone along to another session
        return {**messages.status(self._at(found.id), found.id), "duplicate": True}

    def keep(self, message_id: str, kind: str, task_id: int, text: str, sender: dict[str, Any], priority: str = "",
             brief: dict[str, Any] | None = None) -> tuple[str, dict[str, Any] | None]:
        """
        Keep a message on disk, before its sender is told that it's taken: its id, and the reply when the same one came
        in at the same moment. ValueError when it can't be written. A chat without a session bus keeps nothing.
        """
        if self.chat._attach_bus() is None:
            return "", None
        who = {k: sender[k] for k in ("session", "task") if sender.get(k)}
        message = Message(message_id or messages.new_id(), kind, task_id, text, who, priority=priority, brief=brief or {})
        try:
            # Not while /new gives the queue to another session
            with self.chat._input_lock:
                there = messages.keep(self.chat.session_id, message)
                if there is None:
                    self._got.add(message.id)
        except OSError as exc:
            raise ValueError(f"the message can't be kept on disk, so it wasn't taken: {exc}") from exc
        return message.id, self._duplicate(there, str(who.get("session") or "")) if there is not None else None

    def withdraw(self, message_id: str, sender: str) -> dict[str, Any]:
        """
        Take back a message that waits, for who sent it, and say how it stands. It leaves the queue, and the coordinator
        isn't told that it didn't run. ValueError when it's another sender's, or that can't be written.
        """
        with self.chat._input_lock:
            session = self._at(message_id)
            waits = next(((task, i) for task in self.chat.tasks.tasks.values() for i, text in enumerate(task.queued)
                          if isinstance(text, SentText) and text.message_id == message_id), None)
            held = any(isinstance(text, SentText) and text.message_id == message_id
                       for task in self.chat.tasks.tasks.values() for text in task.held.messages())
            found = messages.find(session, message_id)
            shown = any(message_id in ids for ids in self._shown.values())
            if ((shown or waits is None and not held) and message_id in self._got and found is not None
                    and found.state == QUEUED and str(found.sender.get("session") or "") == sender):
                # Off the queue: its turn begins right now. Or a running one's model may have read it
                return {**messages.told(found), "state": STARTED}
            try:
                stands = messages.withdraw(session, message_id, sender)
            except OSError as exc:
                raise ValueError(f"that it's withdrawn can't be written to disk, so it still waits: {exc}") from exc
            if waits is not None and stands["state"] == WITHDRAWN:
                self._forget(waits[0], take_off(self.chat, *waits))
            elif stands["state"] == WITHDRAWN:
                for task in self.chat.tasks.tasks.values():
                    for text in task.held.messages():
                        if isinstance(text, SentText) and text.message_id == message_id:
                            task.held.remove(text)
        self.chat._notify_session_bus_tasks()
        return stands

    def _forget(self, task: Task, text: str) -> None:
        task.sent = [one for one in task.sent if one is not text]
        command = text.split()[0] if text.startswith("/") else ""
        if (said := self.chat._pastes.expand(str(text)[len(command):]).strip()) in self.chat._from_agents:
            self.chat._from_agents.remove(said)

    def waits(self, text: str) -> bool:
        """Whether a message is kept and has its turn still to come, also once this chat has closed."""
        found = self._try(messages.find, self._at(text.message_id), text.message_id) if (
            isinstance(text, SentText) and text.message_id) else None
        return found is not None and found.state == QUEUED

    # ---------- a turn has it ----------

    def take(self, task: Task, text: str) -> bool:
        """It's off the queue, and handled next (caller holds _input_lock). False when it was withdrawn on disk."""
        task.taken = None
        if isinstance(text, SentText) and text.message_id:
            found = self._try(messages.find, self._at(text.message_id), text.message_id)
            if found is not None and found.state == WITHDRAWN:
                self._forget(task, text)
                return False
            task.taken = text
        return True

    def _claim(self, task: Task, text: str) -> SentText | None:
        """The message that `text` is, when it's the one that was taken off the queue."""
        with self.chat._input_lock:
            taken = task.taken
            if taken is None or self.chat._pastes.expand(taken).strip() != text.strip():
                return None
            task.taken = None
            return taken

    def begins(self, task: Task, text: str) -> SentText | None:
        """A request begins with `text`: the message it is, which counts as started once the request has a run."""
        with self.chat._input_lock:
            message = self._claim(task, text)
            if message is not None and message.message_id:
                task.handling.append((self.chat.session_id, message.message_id))
            return message

    def runs(self, task: Task, run: str) -> None:
        with self.chat._input_lock:
            for session, message_id in task.handling:
                self._try(messages.start, self._at(message_id, session), message_id, run)

    def joins(self, task: Task, text: str) -> bool:
        """The request that's running takes in a message on the way. False when it was withdrawn on disk."""
        if isinstance(text, SentText) and text.message_id:
            session = self._at(text.message_id)
            if self._try(messages.start, session, text.message_id, str(getattr(task.event, "id", "") or ""), True) is False:
                found = self._try(messages.find, session, text.message_id)
                if found is not None and found.state == WITHDRAWN:
                    self._forget(task, text)
                    return False
            # By the chat's own address, also when it's still behind: it can come along before the request ends
            task.handling.append((self.chat.session_id, text.message_id))
        return True

    def notes(self, task: Task, room: int) -> tuple[str, Callable[[], str]] | None:
        """
        The notes for a task's running request, whole and in their order, as far as they fit in `room` characters, and what
        to call once its model has replied to them. Until then they stay in the queue: a turn that ends first leaves them
        for one of their own.
        """
        given: list[SentText] = []
        with self.chat._input_lock:
            for text in task.queued if task.selected_queued is None or task.id != self.chat.tasks.focused else ():
                if is_note(text) and (not text.message_id or self.waits(text)):
                    room -= len(text) + 2
                    if room < 0:
                        break
                    given.append(text)
            self._shown[task.id] = {text.message_id for text in given}
        if not given:
            return None

        def read() -> str:
            with self.chat._input_lock:
                self._shown.pop(task.id, None)
                for text in given:
                    at = next((i for i, one in enumerate(task.queued) if one is text), None)
                    if at is not None:
                        take_off(self.chat, task, at)
                    self.joins(task, text)
            self.chat._notify_session_bus_tasks()
            return "\n\n".join(given)
        return "\n\n".join(given), read

    def ended(self, task: Task, state: str = DONE, why: str = "") -> None:
        """The task's request is over, however it went. One that's cut off because the chat quits isn't."""
        with self.chat._input_lock:
            self._shown.pop(task.id, None)
            handled, task.handling = task.handling, []
            if self.quitting():
                return
            for session, message_id in handled:
                self._try(messages.settle, self._at(message_id, session), message_id, state, why)

    def quitting(self) -> bool:
        """Whether the chat is on its way out: what is queued then is for the next one with the same session."""
        return self.chat._outcomes_over or bool(getattr(self.chat._textual_app, "_user_quit", False))

    @contextlib.contextmanager
    def command(self, task: Task | None, text: str) -> Iterator[None]:
        """Around a command. One that a message brought is over with it, and never repeated."""
        message = self._claim(task, text) if task is not None and text.startswith("/") else None
        with self.at_once(message.message_id if message is not None else ""):
            yield

    @contextlib.contextmanager
    def at_once(self, message_id: str) -> Iterator[None]:
        with self.chat._input_lock:
            session = self._at(message_id) if message_id else ""      # /new changes it
            if message_id:
                self._commands.add(message_id)
        if message_id:
            self._here.command = message_id
            self._try(messages.start, session, message_id)
        try:
            yield
        finally:
            if message_id:
                self._try(messages.settle, session, message_id)
                self._commands.discard(message_id)
                self._here.command = ""

    def command_from(self, command: str) -> str:
        """The session whose message is the `command` that runs now, "" when it's no other session's."""
        message_id = getattr(self._here, "command", "")
        found = self._try(messages.find, self._at(message_id), message_id) if message_id else None
        return str(found.sender.get("session") or "") if found is not None and found.text.split()[:1] == [command] else ""

    def drop(self, text: str, why: str) -> None:
        """A message is off the queue, and won't run."""
        if isinstance(text, SentText) and text.message_id:
            self._try(messages.settle, self._at(text.message_id), text.message_id, DROPPED, why)

    def dismissed(self, task: Task) -> None:
        for text in [*task.queued, *task.held.messages()]:
            self.drop(text, "its task was dismissed")

    # ---------- another session, or the same one again ----------

    def move(self, session: str, to: str) -> None:
        """The chat goes on as another session, with what is queued or runs (caller holds _input_lock)."""
        self._bring(session, to)
        for task in self.chat.tasks.tasks.values():
            task.handling = [(to if at == session else at, message_id) for at, message_id in task.handling]

    def adopt(self, session: str) -> None:
        """What waits at the address of a conversation this chat turns to comes along (caller holds _input_lock)."""
        self._bring(session, self.chat.session_id)

    def _bring(self, session: str, to: str) -> None:
        """Move messages here. What can't be moved stays where it is, in `behind`, and it's tried again (`bring_rest`)."""
        try:
            messages.move(session, to, frozenset(self._commands))
        except (OSError, ValueError) as exc:
            if session not in self.behind:
                self.behind[session] = None
                self.trouble.append(f"Not all messages sent to {session} could be moved to this chat ({exc}). They're kept "
                                    "there, and it's tried again until they're here.")
            return
        if (held := self.behind.pop(session, None)) is not None:
            held.release()

    def bring_rest(self) -> bool:
        """Try again to move what is still behind (caller holds _input_lock). Whether messages came for `restore`."""
        for session in list(self.behind):
            self._bring(session, self.chat.session_id)
        return any(message.id not in self._got for message in self._try(messages.unsettled, self.chat.session_id) or [])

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
                if gave_up(run):
                    self._drop(task, message, f"the session ended {MAX_TRIES} times while it was being handled")
                    return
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
            put(task, with_id(SentText(format_session_message(message.sender, text) + again), message.id, message.priority))
            return
        if (who or self.chat.reports_to) and scope.split(text)[0]:
            self._drop(task, message, "@scope is only the person's to give")
            return
        try:
            given = brief.read(message.brief, text)[0] if message.brief else None
        except ValueError as exc:
            self._drop(task, message, f"its brief can't be read: {exc}")
            return
        waits = with_id(AttachedText(text + again), message.id, message.priority, by_person=not who, brief=given)
        command = text.split()[0].lower() if text.startswith("/") else ""
        if who and who != self.chat.reports_to and command in ("", "/parallel"):
            self.chat._from_agents.append(str(waits)[len(command):].strip())
        put(task, waits)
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
