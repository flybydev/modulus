# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The questions of the chat's tasks: each task has its own queue, and the focused task's first one is on screen. They come
from requests and automatic turns, and are answered with a key here, by an attached viewer or by another session.
"""
from __future__ import annotations

import threading
import uuid
from collections import deque
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual import events
from textual.message import Message
from textual.widgets import RichLog

from modulus.core.resources.human import (
    FROM_SESSION,
    ONE_BY_ONE,
    PERSON,
    UNKNOWN,
    Answer,
    question_kind,
    question_summary,
)
from modulus.terminal.dashboard.textual_screen import DashboardScreen
from modulus.terminal.screen.bottom_dock import BottomDock
from modulus.terminal.tasks.task import REQUEST_STOPPED, cancel_asked


class TaskQuestions(BottomDock):
    """The part of the full-screen chat that puts its tasks' questions and takes the answers."""

    _main_thread_id: int
    _user_quit: bool
    # Whether a key is being taken as an answer: the person is reading, so they expect the question that follows it
    _taking_answer = False

    if TYPE_CHECKING:
        # ModulusTerminalApp (textual_app.py)
        def _focused_task_busy(self) -> bool: ...
        def _begin_quit(self) -> None: ...
        def _transcript_width(self, width: int | None = None) -> int: ...

    class _RefreshBottom(Message):
        pass

    def on_task_questions__refresh_bottom(self, _message: _RefreshBottom) -> None:
        self._refresh_bottom()

    @property
    def _answering(self) -> bool:
        return self._taking_answer

    # ---------- the one to show ----------

    def _task_questions(self, task_id: int | None = None) -> deque[dict[str, Any]]:
        """The questions of a task, or of the focused one when there's no such task."""
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            return chat.tasks.tasks.get(task_id, chat.tasks.current).questions
        if not hasattr(self, "_fallback_questions"):
            self._fallback_questions: deque[dict[str, Any]] = deque()
        return self._fallback_questions

    @property
    def _pending_question(self) -> dict[str, Any] | None:
        """The question to show. One kept from an automatic turn stays open while it can't be shown (_kept_shows)."""
        if getattr(self, "_quit_confirm", None) is not None:
            return self._quit_confirm
        return next((asked for asked in list(self._task_questions()) if "kept" not in asked or self._kept_shows()), None)

    @_pending_question.setter
    def _pending_question(self, value: dict[str, Any] | None) -> None:
        q = self._task_questions()
        if value is None:
            if q:
                q.popleft()
        elif q:
            q[0] = value
        else:
            q.append(value)

    def _kept_shows(self) -> bool:
        """Whether there's room for a kept question: no turn runs, and the person isn't writing or on the dashboard."""
        with self.chat._input_lock:
            if self.chat._draft or self._focused_task_busy():
                return False
        return not any(isinstance(screen, DashboardScreen) for screen in self.screen_stack)

    @property
    def _question_queue(self) -> deque[dict[str, Any]]:
        q = self._task_questions()
        return deque(list(q)[1:])

    @_question_queue.setter
    def _question_queue(self, value: deque[dict[str, Any]]) -> None:
        q = self._task_questions()
        head = q[0] if q else None
        q.clear()
        if head is not None:
            q.append(head)
        q.extend(value)

    def _put_kept_questions(self) -> bool:
        """
        Put what automatic turns of the focused task asked to the person, as soon as it can be shown. Every tick looks,
        so it doesn't matter what it waited for. True when there was something to put.
        """
        chat = self.chat
        if self._user_quit or self._pending_question is not None or not self._kept_shows():
            return False
        task = chat.tasks.current
        if task.inbox is None or all(kept.put_off for kept in task.inbox.kept_questions()):
            return False
        # Another thread is answering or withdrawing one: the next tick looks again, rather than the screen waiting
        if not task.putting.acquire(blocking=False):
            return False
        try:
            return chat.put_kept_questions(task) > 0
        finally:
            task.putting.release()

    # ---------- asking ----------

    def request_user_answer(self, asked: dict[str, Any], task_id: int | None = None, first: bool = False) -> None:
        """
        Queue an ask_user prompt on its task (shown in the dock when that task is focused); `first` puts it before
        those that wait.
        """
        tid = task_id if task_id is not None else asked.get("task_id")
        chat = getattr(self, "chat", None)
        counted = chat.tasks.tasks.get(tid) if chat is not None and tid is not None else None
        if counted is not None and counted.activity is not None:
            counted.activity.questions += 1
        if tid is None and getattr(self, "chat", None) is not None:
            tid = self.chat.tasks.current.id
        asked["task_id"] = tid
        asked.setdefault("id", uuid.uuid4().hex[:8])
        asked.setdefault("answered", False)
        with self._question_lock:
            q = self._task_questions(tid)
            if tid is None or tid == self.chat.tasks.focused:
                if not q:
                    self._question_buf = ""
            task = chat.tasks.tasks.get(tid) if chat is not None and tid is not None else None
            if task is not None:
                # Just after another one went, the rest of that pause holds for this one
                asked["put_at"] = max(asked.get("put_at", task.gone_at), task.gone_at)
            if first:
                q.appendleft(asked)
            else:
                q.append(asked)
        if chat is not None:
            chat.publish_attach({"type": "question", **self._question_info(asked, tid)})
        self._refresh_from_here()

    def _question_info(self, asked: dict[str, Any], task_id: int | None) -> dict[str, Any]:
        chat = getattr(self, "chat", None)
        task = chat.tasks.tasks.get(task_id) if chat is not None and task_id is not None else None
        return {"id": asked.get("id"), "task_id": task_id, "question": asked.get("question", ""),
                "summary": question_summary(asked.get("question", "")),
                "choices": asked.get("choices"), "kind": question_kind(asked.get("choices")),
                "task_title": task.title if task is not None else "", "agent": None, "role": None,
                "destructive": False, **(asked.get("from") or {}),
                **({"kept": True} if "kept" in asked else {}),
                # A question that puts several approvals: each one's own question, in full
                **({"batch": [one["question"] for one in asked["batch"]]} if asked.get("batch") else {})}

    def open_questions(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Unanswered questions of every task, each with what it's published as."""
        with self._question_lock:
            tasks = list(self.chat.tasks.tasks.values())
            return [(a, self._question_info(a, t.id)) for t in tasks for a in t.questions if not a.get("answered")]

    def pending_question_infos(self) -> list[dict[str, Any]]:
        """Unanswered questions of every task, for the attach snapshot."""
        return [info for _, info in self.open_questions()]

    # ---------- answering ----------

    def _handle_question_key(self, event: events.Key) -> None:
        # The answer goes to this one, also when it's withdrawn meanwhile and another takes its place
        asked = self._sync_question()
        if asked is None or self._too_early(asked):
            return
        self._taking_answer = True
        try:
            self._answer_with_key(event, asked)
        finally:
            self._taking_answer = False

    def _answer_with_key(self, event: events.Key, asked: dict[str, Any]) -> None:
        if event.key == "ctrl+o":
            try:
                log = self.query_one("#transcript", RichLog)
                shown = [one["question"] for one in asked.get("batch") or [asked]]
                log.write(Text("\n\n".join(shown)), width=self._transcript_width(), shrink=True)
            except Exception:
                pass
            return
        typed = self._question_buf
        answer = self._type_answer(event, asked.get("choices") or [])
        if answer is not None:
            self._resolve_pending_question(answer, asked)
        elif self._question_buf != typed:
            self._refresh_bottom()

    def answer_question(self, question_id: str, text: str, sender: str = "", from_person: bool = False) -> bool:
        """
        Answer a specific question by id: from the agent of the session `sender`, or from a client that says whether it's
        the person's (`from_person`). False if it was already answered.
        """
        with self._question_lock:
            found = next((a for t in self.chat.tasks.tasks.values() for a in t.questions
                          if a.get("id") == question_id), None)
        if found is None:
            return False
        by = f"{FROM_SESSION}{sender}" if sender else PERSON if from_person else UNKNOWN
        return self._resolve_pending_question(Answer(text, by), asked=found, sender=sender, elsewhere=True)

    def _resolve_pending_question(self, answer: str, asked: dict[str, Any] | None = None, sender: str = "",
                                  elsewhere: bool = False) -> bool:
        """Answer a question (default: the focused task's current one); whoever gets there first wins.

        `elsewhere` says that the answer isn't from this chat's keyboard, whose answers are the person's. Returns False
        when the question was already answered, so two answerers can't collide.
        """
        if not elsewhere:
            answer = Answer(answer, PERSON)
        asked = asked if asked is not None else self._pending_question
        chat = getattr(self, "chat", None)
        task = chat.tasks.tasks.get(asked.get("task_id")) if chat is not None and asked is not None else None
        if task is not None and asked is not None and (
                "kept" in asked or (asked.get("batch") and answer.strip().lower() == ONE_BY_ONE)):
            # Until each is put by itself, none of them is on screen: a withdrawal waits for that. A kept one is off the
            # screen before the inbox has its answer, and mustn't be put again in between
            with task.putting:
                return self._resolve(answer, asked, sender, elsewhere)
        return self._resolve(answer, asked, sender, elsewhere)

    def _resolve(self, answer: str, asked: dict[str, Any] | None, sender: str = "", elsewhere: bool = False) -> bool:
        confirm_quit: bool | None = None
        with self._question_lock:
            quitting = getattr(self, "_quit_confirm", None)
            if quitting is not None and (asked is None or asked is quitting):
                self._quit_confirm = None
                self._question_buf = ""
                confirm_quit = answer.strip().lower() in ("yes", "y")
            else:
                if asked is None:
                    q = self._task_questions()
                    if not q:
                        return False
                    asked = q[0]
                if asked.get("answered"):
                    return False
                was_shown = self._pending_question is asked
                asked["answer"], asked["answered_by"] = answer, sender
                asked["answered"] = True
                chat = getattr(self, "chat", None)
                holders = [t.questions for t in chat.tasks.tasks.values()] if chat is not None else []
                holders.append(self._task_questions(asked.get("task_id")))
                for held in holders:
                    if asked in held:
                        held.remove(asked)
                if was_shown:
                    self._question_buf = ""
                    if elsewhere and chat is not None:
                        chat.tasks.current.question_gone()
        if confirm_quit is not None:
            if confirm_quit:
                self._begin_quit()
            else:
                self._refresh_bottom()
            return True
        # Not the quit confirmation, so the branch above found the question (or returned)
        assert asked is not None
        asked["done"].set()
        chat = getattr(self, "chat", None)
        if chat is not None:
            chat.publish_attach({"type": "question_answered", "id": asked.get("id")})
        if asked.get("then") is not None:
            asked["then"](answer)
        if chat is not None and (task := chat.tasks.tasks.get(asked.get("task_id"))) is not None:
            chat.put_gathered(task)
        self._refresh_from_here()
        return True

    def refresh_soon(self) -> None:
        """Redraw the bottom dock, from any thread."""
        try:
            self.post_message(self._RefreshBottom())
        except Exception:
            pass

    def _refresh_from_here(self) -> None:
        """Redraw the bottom dock: at once on the main thread, else as soon as that gets to it."""
        if threading.get_ident() == self._main_thread_id:
            self._refresh_bottom()
        else:
            self.refresh_soon()

    # ---------- taking questions away ----------

    def cancel_task_questions(self, task_id: int) -> None:
        """
        Release what a request of task_id waits for, on screen or held back, and refresh the bottom dock. Questions
        kept from automatic turns stay: no request waits for them.
        """
        removed = False
        cancelled_ids: list[Any] = []
        with self._question_lock:
            q = self._task_questions(task_id)
            head = q[0] if q else None
            keep: deque[dict[str, Any]] = deque()
            task = self.chat.tasks.tasks.get(task_id)
            if task is not None:
                for held in task.gathering:
                    cancel_asked(held)
                task.gathering.clear()
            for asked in q:
                if asked.get("task_id", task_id) == task_id and "kept" not in asked:
                    cancelled_ids.append(asked.get("id"))
                    cancel_asked(asked)
                    removed = True
                else:
                    keep.append(asked)
            if removed:
                q.clear()
                q.extend(keep)
                if task_id == self.chat.tasks.focused and head is not None:
                    self._question_buf = ""
        if removed:
            self.chat.questions_withdrawn(cancelled_ids, REQUEST_STOPPED)
            self._refresh_from_here()

    def _cancel_all_questions(self) -> None:
        """Release all pending and queued ask_user prompts across every task so tool threads exit."""
        pending: list[dict[str, Any]] = []
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            for t in list(chat.tasks.tasks.values()):
                with t.putting, self._question_lock:
                    pending.extend([*t.questions, *t.gathering])
                    t.questions.clear()
                    t.gathering.clear()
        with self._question_lock:
            if hasattr(self, "_fallback_questions") and self._fallback_questions:
                pending.extend(self._fallback_questions)
                self._fallback_questions.clear()
            self._question_buf = ""
        for asked in pending:
            cancel_asked(asked)
