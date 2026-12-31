# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The questions and approvals of the chat's tasks: those a running request waits on (`_make_task_asker`), and those an
automatic turn left for the person (`put_kept_questions`). Several that can be answered together are put as one
(`_batch`), and any can be taken back before it has an answer (`_take_back`). The screen shows them one at a time.
"""

from __future__ import annotations

import secrets
import threading
import time
from typing import Any

from rich.text import Text

from modulus.core.resources.human import batch_answers, batch_question, question_summary
from modulus.core.text import clip
from modulus.terminal.host import ChatHost
from modulus.terminal.tasks.task import Task, _TaskConsole

# How long the first of several tools run side by side waits for the others' approvals, in seconds: too short to feel
GATHER_SECONDS = 0.25
# How many withdrawn questions are remembered, to tell someone who answers one late
MAX_WITHDRAWN = 50


class QuestionsMixin(ChatHost):
    """Mixin for TerminalChat: what its tasks ask the person."""

    @staticmethod
    def _format_unattended_line(question: str) -> str:
        """Format an unattended refusal or classifier decision as a single concise line."""
        text = (question or "").strip()
        if text.startswith("automatic turn "):
            return text.splitlines()[0]
        # Extract `$ <command>` when ask_user came from run_command approval.
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("$ "):
                cmd = clip(stripped[2:].strip(), 80)
                return (
                    f"automatic turn refused: run `{cmd}` (needs approval); "
                    "answer it yourself or allow it in permissions.toml"
                )
        first = clip(text.splitlines()[0].strip(), 90) if text else "question"
        return (
            f"automatic turn refused: {first} (needs approval); "
            "answer it yourself or allow it in permissions.toml"
        )

    def _make_unattended_reporter(self, task: Task, task_console: Any):
        """Return the single hook for reporting unattended refusals/decisions for a task."""

        def report(question: str) -> None:
            line = self._format_unattended_line(question)
            with self._input_lock:
                task.auto_refusals.append(line)
            task_console.print(Text(f"  {line}", style="yellow"))
            if not line.startswith("automatic turn classifier approved:"):
                self._get_notifier().notify_auto(task.id, line, urgency="high")

        return report

    def _question_kept(self, task: Task, kept: Any) -> None:
        """An automatic turn left a question for the person: say so, now and with a notification."""
        with self._input_lock:
            kept.request = task.requests[-1]["text"] if task.requests else ""
        line = f"waiting for your answer: {question_summary(kept.question, 120)}"
        _TaskConsole(self, task).print(Text(f"  {line} (it shows here once the task is idle and the prompt is empty)",
                                            style="yellow"))
        self._get_notifier().notify_auto(task.id, line, urgency="high")

    def put_kept_questions(self, task: Task, again: bool = False) -> int:
        """
        Put the questions automatic turns of a task left to the person, in the order they were asked; with `again`,
        also those they put off. Several approvals are put as one question. Returns how many were added.
        """
        from modulus.terminal.screen.bottom_dock import EXPECTED_SECONDS
        from modulus.terminal.screen.console import output_is_captured

        # They asked for them, and here: a command's output is captured when it came from elsewhere. Only for a moment:
        # one that shows once a long turn has ended comes by itself
        expected = time.monotonic() + EXPECTED_SECONDS if again and not output_is_captured() else 0.0
        app = self._textual_app
        if app is None or task.inbox is None:
            return 0
        put = []
        with task.putting:
            with self._input_lock:
                shown = {one.get("kept") for asked in task.questions for one in (asked, *asked.get("batch", ()))}
                for kept in task.inbox.kept_questions():
                    if kept.id not in shown and (again or not kept.put_off):
                        kept.put_off = False
                        put.append(kept)
            asks: list[dict[str, Any]] = [{
                "question": kept.question, "choices": kept.choices, "answer": None, "done": threading.Event(),
                "from": kept.info, "kept": kept.id, "put_at": time.monotonic(), "item": kept.batch,
                "expected": expected,
                "then": lambda answer, k=kept: self._kept_answered(task, k, answer),
            } for kept in put]
            self._put_questions(task, asks)
        return len(put)

    def _put_questions(self, task: Task, asks: list[dict[str, Any]]) -> None:
        """Put questions to the person in order, those that can be answered together (`item`) as one."""
        app = self._textual_app
        if app is None:
            return
        together = [asked for asked in asks if asked.get("item") is not None]
        if len(together) > 1:
            at = asks.index(together[0])
            asks = [asked for asked in asks if asked.get("item") is None]
            asks.insert(at, self._batch(task, together))
        for asked in asks:
            app.request_user_answer(asked, task_id=task.id)

    def _batch(self, task: Task, asks: list[dict[str, Any]]) -> dict[str, Any]:
        """One question for several approvals. Its answer is each one's; "choose one by one" puts them singly."""
        items = [asked["item"] for asked in asks]
        question, choices = batch_question(items)
        whose = [{k: v for k, v in asked["from"].items() if k in ("agent", "role", "caller")} for asked in asks]

        def answered(answer: str) -> None:
            answers = batch_answers(answer, items)
            app = self._textual_app
            if answers is None and app is not None:
                with task.putting:
                    kept = {k.id for k in task.inbox.kept_questions()} if task.inbox is not None else set()
                    for asked in reversed(asks):
                        # Not one that was withdrawn since the answer
                        if not asked.get("cancelled") and ("kept" not in asked or asked["kept"] in kept):
                            asked["put_at"] = time.monotonic()
                            app.request_user_answer(asked, task_id=task.id, first=True)
                self._release_if_stopped(task)
                return
            for asked, own in zip(asks, answers or []):
                asked["answer"], asked["answered"] = own, True
                asked["done"].set()
                if asked.get("then") is not None:
                    asked["then"](own)

        return {"question": question, "choices": choices, "answer": None, "done": threading.Event(), "batch": asks,
                "from": {**(whose[0] if all(w == whose[0] for w in whose) else {}),
                         "destructive": any(asked["from"].get("destructive") for asked in asks)},
                # A key meant for what was there before mustn't answer for all of them
                "put_at": time.monotonic(), "then": answered,
                "expected": max(asked.get("expected", 0.0) for asked in asks),
                **({"kept": "batch"} if "kept" in asks[0] else {})}

    def _gather(self, task: Task, asked: dict[str, Any], together: bool) -> bool:
        """
        Hold an approval back so it's put with others: while a request waits for another answer, until it has it, and
        for a moment when tools run side by side (`together`). False for one to put at once: nothing else can be waiting.
        """
        with self._input_lock:
            if asked.get("item") is None or not (together or task.held_by_question()):
                return False
            task.gathering.append(asked)
            starts = len(task.gathering) == 1
        if starts:
            timer = threading.Timer(GATHER_SECONDS, self.put_gathered, args=(task,))
            timer.daemon = True
            timer.start()
        return True

    def put_gathered(self, task: Task) -> None:
        """Put the approvals held back, unless a request still waits for an answer (they're put once it has it)."""
        with task.putting:
            with self._input_lock:
                if task.has_live_question() or not task.gathering:
                    return
                asks = list(task.gathering)
                task.gathering.clear()
            self._put_questions(task, asks)
        self._release_if_stopped(task)

    def _release_if_stopped(self, task: Task) -> None:
        """Release who waits for questions put while the task was being stopped: nothing else would."""
        if task.status == "stopped" and self._textual_app is not None:
            self._textual_app.cancel_task_questions(task.id)

    def _kept_answered(self, task: Task, kept: Any, answer: str) -> None:
        console = _TaskConsole(self, task)
        if not answer.strip():
            kept.put_off = True
            console.print(Text("  Left waiting: /watchers ask shows it again", style="dim"))
            return
        paused = task.inbox.check_auto_limit()
        message = task.inbox.answer_question(kept.id, answer)
        if message is None:
            console.print(Text("  That question was withdrawn meanwhile: your answer wasn't used", style="yellow"))
        elif paused:
            console.print(Text(f"  Your answer is saved, but automatic turns are paused ({paused}), so the agent hasn't "
                               f"been told. Send it this yourself:\n  {message}", style="yellow"))

    def drop_kept_questions(self, task: Task) -> None:
        """Forget what automatic turns of a task asked, also what's on screen (/new)."""
        if task.inbox is not None:
            task.inbox.drop_questions()
        with task.putting, self._input_lock:
            gone = [asked for asked in task.questions if "kept" in asked]
            for asked in gone:
                task.questions.remove(asked)
                asked["answered"] = True
        self.questions_withdrawn([asked["id"] for asked in gone], "its conversation was started over")
        if gone:
            self.put_gathered(task)

    def questions_withdrawn(self, ids: list[str], reason: str) -> None:
        """Questions left the screen without an answer: tell who follows the session, and remember why."""
        if not ids:
            return
        reason = " ".join(reason.split())[:200]
        with self._input_lock:
            for qid in ids:
                self._withdrawn[qid] = reason
            for old in list(self._withdrawn)[:-MAX_WITHDRAWN]:
                del self._withdrawn[old]
        for qid in ids:
            self.publish_attach({"type": "question_answered", "id": qid, "withdrawn": True, "reason": reason})

    def _live_questions(self, task: Task) -> list[tuple[str, str]]:
        """The questions a request of the task is waiting on, each of several put as one by itself."""
        with self._input_lock:
            asks = [one for asked in (*task.questions, *task.gathering) for one in asked.get("batch") or [asked]]
            return [(one["id"], one["question"]) for one in asks if "kept" not in one and one.get("id")]

    def _take_back(self, task: Task, question_id: str, reason: str) -> str | None:
        """
        Take a question off the screen: a kept one by the id it's kept with, or one a request waits on, which goes on
        without an answer. Others that were put in one question with it are put again without it. Returns its text,
        or None when it isn't there.
        """
        app = self._textual_app
        if app is None:
            return None
        taken: dict[str, Any] | None = None
        shown: str | None = None
        rest: list[dict[str, Any]] = []
        first = False
        with task.putting:
            with self._input_lock:
                for asked in [*task.questions, *task.gathering]:
                    parts = asked.get("batch") or [asked]
                    taken = next((one for one in parts if one.get("kept", one.get("id")) == question_id), None)
                    if taken is not None:
                        break
                if taken is None:
                    return None
                if any(one is asked for one in task.questions):
                    shown, first = asked["id"], task.questions[0] is asked
                    rest = [one for one in parts if one is not taken]
                    if app._pending_question is asked:
                        app._question_buf = ""
                    task.questions.remove(asked)
                    task.question_gone()
                else:
                    task.gathering.remove(asked)
                asked["answered"] = True
            taken["withdrawn"] = reason
            try:
                if shown is not None:
                    self.questions_withdrawn([shown], reason)
                if rest:
                    again = self._batch(task, rest) if len(rest) > 1 else rest[0]
                    again["put_at"] = time.monotonic()
                    app.request_user_answer(again, task_id=task.id, first=first)
                    self._release_if_stopped(task)
                else:
                    self.put_gathered(task)
            finally:
                # Only now: who waited for it sees whether others still hold up the task
                taken["done"].set()
        app.refresh_soon()
        return taken["question"]

    def _make_task_asker(self, task: Task):
        """Return an ask(question, choices) callable for a task (never asking(None))."""
        from modulus.core.resources.human import NoOneToAsk, QuestionWithdrawn, asks_together, batch_item, question_info

        app = self._textual_app

        def ask(question: str, choices: list[str] | None) -> str:
            cur_app = self._textual_app or app
            if cur_app is None:
                raise NoOneToAsk()
            asked: dict[str, Any] = {
                "id": secrets.token_hex(4),
                "question": question,
                "choices": choices,
                "answer": None,
                "done": threading.Event(),
                "task_id": task.id,
                "from": question_info(),
                "item": batch_item(),
            }
            with self._input_lock:
                prev_status = task.status
                task.status = "waiting"
                task.doing = "needs approval"
            if not self._gather(task, asked, asks_together()):
                cur_app.request_user_answer(asked, task_id=task.id)
                self._release_if_stopped(task)
            self._update_task_reports()
            try:
                asked["done"].wait()
            finally:
                with self._input_lock:
                    for held in (task.questions, task.gathering):
                        if any(one is asked for one in held):
                            held.remove(asked)
                    if task.status == "waiting" and not task.held_by_question():
                        task.status = prev_status if prev_status == "running" else "running"
                        task.doing = "working"
                self._update_task_reports()
            if asked.get("cancelled"):
                raise NoOneToAsk()
            if "withdrawn" in asked:
                raise QuestionWithdrawn(asked["withdrawn"])
            return asked["answer"] or ""

        return ask
