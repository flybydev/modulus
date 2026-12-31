# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The job a task coordinates, apart from its requests: a coordinator's request ends when the parts are handed out, and the
job goes on while its workers are at them.

A task has a job from when a worker of its is busy (or is starting, or has reported) until nothing is left of it:

- "open": something goes on by itself. A worker runs, merges or waits for an answer; a report of theirs isn't handled
  yet; or the task has a queued message, a monitor, a helper or a question of its own.
- "stalled": nothing does, but the flow says that the job isn't finished (the chat's `job_left` function), or a worker
  that coordinates has a stalled job itself. It takes a message to go on.
- "done": neither. A worker that's live but has nothing to do doesn't hold a job open.

What a worker is doing is read from its registry entry. The session this one reports to is told by outcomes.py when a
request ends, and by `look` when the state changes without one. The note that a job is open is on disk
(reports.job_note), so "done" is told once, also when the session restarts in between.

The same note has what the task said in automatic turns that weren't reported (`keep`): a problem that a coordinator only
states reaches the session above with the next outcome, whatever that is about.
"""

from __future__ import annotations

import os
import threading
import time
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from modulus.core.crash import scrub_secrets
from modulus.core.git import merge_queue
from modulus.core.sessions import protocol, reports
from modulus.core.sessions.bus import with_session_context
from modulus.terminal.sessions.rounds import json_size

# How often `look` looks. A state that changed has to be there twice before it's told: a worker that just ended a
# request may be about to get the next one
LOOK_SECONDS = 2.0
# The room for what a task said that wasn't reported, together, in bytes as JSON. What doesn't fit is reported at once
MAX_NOTES_BYTES = 6 * 1024


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


@dataclass(frozen=True)
class Job:
    # Workers with something to do, their merges (and this session's own) that haven't ended, and the workers that wait
    # for an answer. A worker is in one of the first and the last
    running: int = 0
    merging: int = 0
    blocked: int = 0
    # What else goes on by itself, and what doesn't, in words
    waits: tuple[str, ...] = ()
    left: tuple[str, ...] = ()

    @property
    def state(self) -> str:
        if self.running or self.merging or self.blocked or self.waits:
            return "open"
        return "stalled" if self.left else "done"

    def data(self) -> dict[str, Any]:
        return {"state": self.state, "running": self.running, "merging": self.merging, "blocked": self.blocked,
                "waits_for": [*self.waits, *self.left]}

    def line(self) -> str:
        if self.state == "done":
            return "Job done: no worker is at work on it, and nothing waits."
        counts = [text for n, text in ((self.running, _count(self.running, "worker running", "workers running")),
                                       (self.merging, _count(self.merging, "merge queued or going", "merges queued or going")),
                                       (self.blocked, _count(self.blocked, "worker waiting for an answer",
                                                             "workers waiting for an answer"))) if n]
        said = "; ".join([*counts, *self.waits, *self.left])
        if self.state == "open":
            return f"Job open, not done: {said}. It goes on by itself, and a report comes when it's done or needs something."
        return f"Job open, but nothing is at work on it: {said}. It goes on when this session gets a message."


def own_work(chat: Any, task: Any) -> list[str]:
    """What a task has going besides the request it's on, in words."""
    from modulus.terminal.sessions.reporting import ReportNotice

    with chat._input_lock:
        # A notice only says that reports wait, and those are counted themselves
        queued = sum(not isinstance(text, ReportNotice) for text in task.queued) if task.status != "stopped" else 0
        held = task.held_by_question()
        inbox = task.inbox
    kept = len(inbox.kept_questions()) if inbox is not None else 0
    helpers = sum(w["kind"] == "helper" for w in inbox.list_watchers()) if inbox is not None else 0
    monitors = chat.background(task).monitor_count
    return [text for n, text in (
        (queued, _count(queued, "message queued for it", "messages queued for it")),
        (kept + held, _count(kept + held, "question of its own open", "questions of its own open")),
        (helpers, _count(helpers, "background helper running", "background helpers running")),
        (monitors, _count(monitors, "monitor that can wake it", "monitors that can wake it"))) if n]


def busy(chat: Any, task: Any) -> bool:
    """Whether a request of the task runs, or its end is still being told."""
    app = chat._textual_app
    return task.telling or task.status in ("running", "waiting") or task.id in (getattr(app, "_busy_tasks", None) or ())


def task_state(chat: Any, task: Any) -> str:
    """What a task is doing, for its registry entry: "blocked" (it waits for an answer), "running" or "idle"."""
    if task.held_by_question():
        return "blocked"
    if busy(chat, task):
        return "running"
    if task.inbox is not None and task.inbox.kept_questions():
        return "blocked"
    return "running" if own_work(chat, task) else "idle"


def _states(entry: dict[str, Any]) -> set[str]:
    """What a worker is doing, from its registry entry: its tasks' states, and "stalled" for a stalled job."""
    tasks = [t for t in entry.get("tasks") or [] if isinstance(t, dict)]
    states = {str(t["state"]) for t in tasks if t.get("state")}
    if not states:
        # It hasn't said yet: at work for as long as it's open, as reports.job_open has it
        return {"running"}
    jobs = {str(t["job"].get("state")) for t in tasks if isinstance(t.get("job"), dict)}
    return states | ({"running"} if "open" in jobs else set()) | ({"stalled"} if "stalled" in jobs else set())


class Jobs:
    """The jobs of one session's tasks. Everything that reads files or asks the flow is done without the chat's lock."""

    def __init__(self, chat: Any, session: str, coordinator: str) -> None:
        self.chat, self.session, self.coordinator = chat, session, coordinator
        # The conversation the jobs belong to
        self.conversation: str = chat.conversation
        # What the registry entry and the snapshot say of the jobs that aren't done, by task
        self.shown: dict[int, dict[str, Any]] = {}
        # The state each task's job had at the last look
        self._seen: dict[int, str] = {}
        self._looked = 0.0
        # The reports each task's last request has handled. They're closed only after its outcome is told, while the task is
        # still busy, and a look at the job in between must not take them for news: a job told as done would be told again
        self._handled: dict[int, frozenset[str]] = {}
        # How many jobs of each task were told as done or left behind: what was read before that is out of date
        self._ended: Counter[int] = Counter()
        # Held while a job's note on disk is changed: a request's thread and the reports' both do
        self._noting = threading.Lock()

    def of(self, task: Any, read: Collection[str] | None = None) -> Job | None:
        """
        The job a task coordinates now, None without one. Apart from the task's own request, which the caller knows of;
        `read` are the reports that request has handled, given as it ends.
        """
        with self.chat._input_lock:
            tasks = set(self.chat.tasks.tasks)

        def mine(owner: int | None) -> bool:
            return (owner if owner in tasks else min(tasks)) == task.id

        with self._noting:
            ended = self._ended[task.id]
        workers = [w for owner, found in reports.workers_by_task(self.session).items() if mine(owner) for w in found]
        with self._noting:
            if read is not None:
                self._handled[task.id] = frozenset(read)
            # Once the task isn't busy, those that are still there wait for another try: its request failed after all
            handled = self._handled.get(task.id, frozenset()) if read is not None or busy(self.chat, task) else frozenset()
        waiting = [r for r in reports.pending(self.session) if r.id not in handled and r.kind != protocol.ANSWER
                   and mine(reports.opened_by(r))]
        # One that was passed up holds up the worker it came through
        asking = {(reports.passed(r) or [r.worker])[-1] for r in waiting if r.kind == protocol.QUESTION}
        news = sum(r.kind != protocol.QUESTION for r in waiting)
        doing = {str(w.get("session_id")): _states(w) for w in workers}
        blocked = asking | {who for who, states in doing.items() if "blocked" in states}
        running = {who for who, states in doing.items() if "running" in states} - blocked
        merging = sum(int(w.get("merging") or 0) for w in workers)
        stalled = sum("stalled" in states for who, states in doing.items() if who not in blocked | running)
        starting = reports.pane_starting(self.session, task.id, worker=True)
        back = len(reports.restarting(self.session) - set(doing)) if mine(None) else 0
        with self._noting:
            over = self._ended[task.id] != ended
            note = {} if over else reports.job_note(self.session, task.id)
            if note is None:
                if not (running or blocked or merging or waiting or starting or stalled):
                    return None
                reports.note_job(self.session, task.id, {"since": time.time(), "told": "", "up": self.coordinator})
            elif note.get("restarting"):
                reports.note_job(self.session, task.id, {**note, "restarting": None})
        if over:
            return self.of(task)        # what was read above is from before the job was over
        waits = [text for n, text in (
            (news, _count(news, "report of a worker not handled yet", "reports of workers not handled yet")),
            (starting, "a worker starting"),
            (back, _count(back, "worker restarting", "workers restarting"))) if n]
        left = [_count(stalled, "worker whose own job is stalled", "workers whose own jobs are stalled")] if stalled else []
        return Job(len(running), merging + len(merge_queue.going()), len(blocked),
                   (*waits, *own_work(self.chat, task)), (*left, *self._left(task)))

    def _left(self, task: Any) -> list[str]:
        """What the flow says is left of the job (its chat's `job_left` function)."""
        ask = self.chat._hook("job_left")
        if ask is None:
            return []
        with with_session_context(self.session, task.id, os.environ.get("MODULUS_CWD") or os.getcwd(), self.conversation):
            said = str(ask(task.session_id) or "").strip()
        return [said] if said else []

    def show(self, task: Any, job: Job | None) -> None:
        """What others read of the job between two reports."""
        if job is None or job.state == "done":
            self.shown.pop(task.id, None)
        else:
            self.shown[task.id] = job.data()

    def told(self, task: Any) -> str:
        """The state of its job that the coordinator last heard, "" for none."""
        return str((reports.job_note(self.session, task.id) or {}).get("told") or "")

    def report_id(self, task: Any) -> str:
        """The id of the report that a task's job is done. The same one again if the session dies while it's posted."""
        note = reports.job_note(self.session, task.id) or {}
        return f"job-{self.session}-{task.id}-{int(float(note.get('since') or 0) * 1000)}"

    def was_told(self, task: Any, job: Job) -> None:
        """The coordinator has heard the job's state. One that's done is over."""
        self._seen.pop(task.id, None)
        with self._noting:
            if job.state == "done":
                self._ended[task.id] += 1
                reports.drop_job(self.session, task.id)
            elif (note := reports.job_note(self.session, task.id)) is not None and note.get("told") != job.state:
                reports.note_job(self.session, task.id, {**note, "told": job.state})

    def notes(self, task: Any) -> list[dict[str, Any]]:
        """What the task said that its coordinator wasn't told yet, oldest first: {"at": when, "answer": the text}."""
        return list((reports.job_note(self.session, task.id) or {}).get("notes") or [])

    def keep(self, task: Any, answer: str) -> bool:
        """Hold what an automatic turn said for the next outcome. False when there's no room: it has to be told now."""
        answer = scrub_secrets(answer.strip())
        if not answer:
            return True
        with self._noting:
            note = reports.job_note(self.session, task.id)
            if note is None:
                return False
            notes = [*(note.get("notes") or []), {"at": time.time(), "answer": answer}]
            if sum(json_size(one["answer"]) for one in notes) > MAX_NOTES_BYTES:
                return False
            reports.note_job(self.session, task.id, {**note, "notes": notes})
        return True

    def notes_told(self, task: Any, count: int) -> None:
        """The coordinator has the first `count` notes."""
        with self._noting:
            note = reports.job_note(self.session, task.id)
            if note is not None:
                reports.note_job(self.session, task.id, {**note, "notes": (note.get("notes") or [])[count:]})

    def look(self) -> None:
        """Every LOOK_SECONDS: bring what's shown up to date, and tell what changed while no request ran."""
        if time.monotonic() - self._looked < LOOK_SECONDS:
            return
        self._looked = time.monotonic()
        with self.chat._input_lock:
            tasks = list(self.chat.tasks.tasks.values())
        for task in tasks:
            job = self.of(task)
            state = job.state if job is not None else ""
            before, self._seen[task.id] = self._seen.get(task.id), state
            if job is None or busy(self.chat, task):
                # While a request runs, the job is open whatever its workers do
                self._seen.pop(task.id, None)
                if job is None or job.state == "open":
                    self.show(task, job)
                continue
            if state in ("done", "stalled") and state == before and state != self.told(task):
                if self.coordinator and not self.chat._push_job(task, job):
                    continue        # it couldn't be written: tried again
                self.was_told(task, job)
            if state != "done" or state == before:
                self.show(task, job)

    def left_behind(self, task: Any, back: str) -> str:
        """
        A task turns to another conversation: what the flow says is left of its job, "" for nothing. The coordinator is told,
        and the job is over here, or the new conversation, which has no plan, would report it done. `back` is the
        conversation that has the plan, "" when it's deleted.
        """
        if reports.job_note(self.session, task.id) is None or not (left := "; ".join(self._left(task))):
            return ""
        self.chat._push(task, f"The session turned to another conversation while its job was open: {left}. " + (
            f"The plan is in the conversation before (--resume {back})." if back else "Its plan was deleted."))
        self._seen.pop(task.id, None)
        self.shown.pop(task.id, None)
        with self._noting:
            self._ended[task.id] += 1
            reports.drop_job(self.session, task.id)
        return left

    def leave(self) -> None:
        """
        The session closes, or becomes another one: tell the coordinator about jobs that are open, since their workers
        can't report here any more. A session that restarts is back in a moment, and only notes that.
        """
        with self.chat._input_lock:
            tasks = list(self.chat.tasks.tasks.values())
        for task in tasks:
            note = reports.job_note(self.session, task.id)
            if note is None:
                continue
            if getattr(self.chat, "restart_argv", None):
                with self._noting:
                    note = reports.job_note(self.session, task.id) or note
                    reports.note_job(self.session, task.id, {**note, "restarting": time.time()})
                continue
            job = self.of(task)
            if job is not None and self.coordinator and not self.chat._push_job_left(
                    self.coordinator, self.session, task, job, self.notes(task), self.conversation):
                continue        # it couldn't be written: the session tells it when it's back
            reports.drop_job(self.session, task.id)
