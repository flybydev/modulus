# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Delivering automatic wake-up messages back to the interactive task that started a background
watcher or scheduled a timer, and spawning agent-started background tasks, from another thread.

The runtime that owns the task (the interactive terminal chat) binds a ``TaskInbox`` with
``with_inbox(...)`` and a task spawner callback with ``with_spawner(...)``; tools capture them
on the calling thread with ``require_inbox()`` and ``require_spawner()``. Requests without an
interactive terminal chat (``--print``, HTTP API, legacy loop) have neither, and calling them
raises ``NoInbox`` or ``NoTaskSpawner``.

The inbox also keeps the questions an unattended turn leaves for the person (``human.ask_later``): the
chat puts them to the person once they're back, and the answer is delivered as an automatic message.
"""

from __future__ import annotations

import contextvars
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from modulus.core.resources.background import MONITOR_KINDS, Monitor, Shell, clip_command, wait_for_exit

AUTOMATIC_PREFIX = "[automatic]"
SESSION_MESSAGE_PREFIX = "[from session "
MAX_PENDING_WAKEUPS = 20
MAX_KEPT_QUESTIONS = 20
# Monitors that ended and shells that exited, kept to be listed; the oldest go first
MAX_ENDED = 20
# 0: no limit. A session that coordinates several workers needs many, and DEFAULT_MAX_AUTO_COST_USD bounds the spending
DEFAULT_MAX_AUTO_TURNS_PER_HOUR = 0
DEFAULT_MAX_AUTO_COST_USD = 2.0
DEFAULT_MAX_AGENT_TASKS = 4

TaskSpawner = Callable[[str, str], int]

_inbox: contextvars.ContextVar[TaskInbox | None] = contextvars.ContextVar("modulus_inbox", default=None)
_spawner: contextvars.ContextVar[TaskSpawner | None] = contextvars.ContextVar("modulus_spawner", default=None)

_watcher_seq_lock = threading.Lock()
_watcher_seq = 0


def _next_watcher_id() -> str:
    global _watcher_seq
    with _watcher_seq_lock:
        _watcher_seq += 1
        return f"w{_watcher_seq}"


class NoInbox(Exception):
    """The request didn't come from an interactive terminal task that can receive wake-ups."""

    def __init__(self) -> None:
        super().__init__("no task inbox here: wake-ups are only available in an interactive terminal session")


class NoTaskSpawner(Exception):
    """The request didn't come from an interactive terminal chat that can spawn background tasks."""

    def __init__(self) -> None:
        super().__init__("no task spawner here: starting background tasks is only available in an interactive terminal session")


def is_automatic(text: str) -> bool:
    """True when ``text`` is an automatic wake-up/watcher or inter-session message rather than user input."""
    stripped = text.lstrip()
    return stripped.startswith(AUTOMATIC_PREFIX) or stripped.startswith(SESSION_MESSAGE_PREFIX)


@dataclass
class _WatcherEntry:
    id: str
    kind: str
    label: str | Callable[[], str]
    created_at: float
    fire_at: float | None
    cancel: Callable[[], None]
    every: float = 0.0
    restored: bool = False
    meta: dict[str, Any] = field(default_factory=dict)
    since: float = 0.0
    last_event: dict[str, Any] | None = None
    ended: dict[str, Any] | None = None


class Watch:
    """
    A registered watcher's handle, for the code that does the watching. Calling it takes the watcher off the list
    without a word (it never started, or isn't a monitor); a monitor that's over says why with `end` or `fail`.
    """

    def __init__(self, inbox: TaskInbox, entry: _WatcherEntry, generation: int) -> None:
        self._inbox = inbox
        self._entry = entry
        self._generation = generation

    def __call__(self) -> None:
        self._inbox._forget(self._entry)

    def event(self, what: str) -> None:
        """It fired: `what` is its last event from now on."""
        self._entry.last_event = {"what": " ".join(what.split())[:200], "at": time.time()}
        self._inbox._notify_change()

    def end(self, reason: str) -> None:
        """It's over: kept as ended with the reason, which the chat prints. Nothing when it was cancelled before."""
        self._inbox._end(self._entry, reason)

    def fail(self, error: BaseException) -> None:
        """
        Its thread died of `error`. Ends it, records the crash, and wakes the task, whose agent may be relying on it.
        """
        from modulus.core.crash import record_crash, scrub_secrets

        reason = scrub_secrets(f"{type(error).__name__}: {error}")
        if not self._inbox._end(self._entry, reason):
            return
        record_crash(type(error), error, error.__traceback__)
        name = self._inbox._monitor(self._entry).name
        try:
            self._inbox.deliver(f"{AUTOMATIC_PREFIX} {name} ended: {reason}\nIt no longer wakes you: start it again if "
                                "you still need it.", generation=self._generation)
        except Exception:
            # Waking the task may be what failed: the chat's line and the list still say the monitor ended
            pass


@dataclass
class KeptQuestion:
    """A question an unattended turn left for the person, until they answer it."""

    # What it's about: the same key again is the same question, not a second one
    key: str
    question: str
    choices: list[str] | None
    # Takes the question and the answer, and returns what to tell the task about it
    on_answer: Callable[[KeptQuestion, str], str]
    # Who asked and what an approval is for (see human.question_info)
    info: dict[str, Any] = field(default_factory=dict)
    # How it's put in one question with others that wait too (human.BatchItem), or None: always alone
    batch: Any = None
    # The request that asked it, in a few words
    request: str = ""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    asked_at: float = field(default_factory=time.time)
    # The person looked at it and left it for later: it isn't put to them again by itself
    put_off: bool = False
    # Where it was asked (the workspace, the session): the answer is handled there, whichever thread it comes on
    context: contextvars.Context = field(default_factory=contextvars.copy_context, repr=False)


class TaskInbox:
    """
    Thread-safe delivery channel, watcher registry, automatic-work limiter, and the questions kept for the
    person, for one terminal task.
    """

    def __init__(
        self,
        deliver_fn: Callable[[str], None],
        max_pending: int = MAX_PENDING_WAKEUPS,
        max_turns_per_hour: int = DEFAULT_MAX_AUTO_TURNS_PER_HOUR,
        max_auto_cost: float = DEFAULT_MAX_AUTO_COST_USD,
        on_change: Callable[[], None] | None = None,
        on_question: Callable[[KeptQuestion], None] | None = None,
        on_end: Callable[[Monitor], None] | None = None,
        withdraw_fn: Callable[[str], bool] | None = None,
        take_back: Callable[[str, str], str | None] | None = None,
        live_questions: Callable[[], list[tuple[str, str]]] | None = None,
    ) -> None:
        self._deliver = deliver_fn
        self._withdraw = withdraw_fn
        self._max_pending = max_pending
        self.max_turns_per_hour = max_turns_per_hour
        self.max_auto_cost = max_auto_cost
        self._on_change = on_change
        self._on_question = on_question
        self._on_end = on_end
        # The chat's: take a question of this task off the screen (its id and why; returns its text, or None when it
        # isn't there), and the ones a request is waiting on, as (id, text)
        self._take_back = take_back
        self._live_questions = live_questions
        self._questions: dict[str, KeptQuestion] = {}
        self._allowed_once: set[str] = set()
        self._lock = threading.Lock()
        self._pending: dict[str, _WatcherEntry] = {}
        self._ended: list[_WatcherEntry] = []
        self._shells: list[Shell] = []
        self._closed = False
        self._closed_snapshot: dict[str, Any] | None = None
        self._generation = 0
        self._auto_turn_times: list[float] = []
        self._auto_cost: float = 0.0
        self._paused_notified: bool = False

    def _notify_change(self) -> None:
        cb = self._on_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    @property
    def auto_cost(self) -> float:
        with self._lock:
            return self._auto_cost

    def check_auto_limit(self, now: float | None = None) -> str | None:
        """Return a human-readable reason if an automatic-work cap is reached, else None."""
        t = time.monotonic() if now is None else now
        cutoff = t - 3600.0
        with self._lock:
            self._auto_turn_times = [ts for ts in self._auto_turn_times if ts > cutoff]
            if self.max_turns_per_hour > 0 and len(self._auto_turn_times) >= self.max_turns_per_hour:
                return f"{self.max_turns_per_hour} per hour reached"
            if self.max_auto_cost > 0 and self._auto_cost >= self.max_auto_cost:
                return f"${self.max_auto_cost:g} automatic cost cap reached"
            self._paused_notified = False
            return None

    def remaining_auto_cost(self) -> float | None:
        """Remaining automatic dollar budget for this task, or None if unlimited."""
        with self._lock:
            if self.max_auto_cost <= 0:
                return None
            return max(0.0, self.max_auto_cost - self._auto_cost)

    def mark_paused_notified(self) -> bool:
        """Return True the first time a pause is reported (False on subsequent calls until reset)."""
        with self._lock:
            if self._paused_notified:
                return False
            self._paused_notified = True
            return True

    def record_auto_turn(self, cost: float = 0.0, now: float | None = None) -> None:
        """Record one completed automatic wake-up turn and its dollar cost."""
        t = time.monotonic() if now is None else now
        cutoff = t - 3600.0
        with self._lock:
            self._auto_turn_times = [ts for ts in self._auto_turn_times if ts > cutoff]
            self._auto_turn_times.append(t)
            if cost > 0:
                self._auto_cost += cost
        self._notify_change()

    def reset_auto_limits(self) -> None:
        """Reset per-task automatic turn and cost counters (e.g. on /new)."""
        with self._lock:
            self._auto_turn_times.clear()
            self._auto_cost = 0.0
            self._paused_notified = False
        self._notify_change()

    def keep_question(self, question: KeptQuestion) -> KeptQuestion | None:
        """
        Keep a question for the person. Returns the one that's kept: an earlier one about the same thing, if there is
        one. None when it can't be: the inbox is closed, or too many wait already.
        """
        with self._lock:
            earlier = next((q for q in self._questions.values() if q.key == question.key), None)
            if earlier is not None:
                return earlier
            if self._closed or len(self._questions) >= MAX_KEPT_QUESTIONS:
                return None
            self._questions[question.id] = question
        if self._on_question is not None:
            self._on_question(question)
        self._notify_change()
        return question

    def kept_questions(self) -> list[KeptQuestion]:
        """The questions waiting for the person, in the order they were asked."""
        with self._lock:
            return list(self._questions.values())

    def has_question(self, key: str) -> bool:
        return any(q.key == key for q in self.kept_questions())

    def answer_question(self, question_id: str, answer: str) -> str | None:
        """
        The person's answer to a kept question: handled where it was asked, then delivered to the task. Returns
        the message, or None when the question is no longer kept.
        """
        with self._lock:
            question = self._questions.pop(question_id, None)
        if question is None:
            return None
        message = f"{AUTOMATIC_PREFIX} {question.context.run(question.on_answer, question, answer)}"
        self._notify_change()
        self.deliver(message)
        return message

    def drop_question(self, key: str) -> None:
        """Forget the question about `key`: it was settled another way."""
        with self._lock:
            dropped = [qid for qid, q in self._questions.items() if q.key == key]
            for qid in dropped:
                del self._questions[qid]
        for qid in dropped:
            if self._take_back is not None:
                self._take_back(qid, "it was settled another way")
        if dropped:
            self._notify_change()

    def withdraw_question(self, question_id: str, reason: str) -> str | None:
        """
        Take back a question of this task that no longer needs an answer: a kept one, or one a request (a helper's
        tool call, say) is waiting on, which goes on without an answer. Returns its text, or None when no such
        question of this task is open.
        """
        with self._lock:
            question = self._questions.pop(question_id, None)
        shown = self._take_back(question_id, reason) if self._take_back is not None else None
        if question is None:
            return shown
        self._notify_change()
        return question.question

    def open_questions(self) -> list[tuple[str, str]]:
        """The questions of this task that can be withdrawn, as (id, text): the kept ones, then those being asked."""
        live = self._live_questions() if self._live_questions is not None else []
        return [(q.id, q.question) for q in self.kept_questions()] + live

    def drop_questions(self) -> None:
        """Forget every kept question and one-time approval (e.g. on /new)."""
        with self._lock:
            self._questions.clear()
            self._allowed_once.clear()
        self._notify_change()

    def allow_once(self, key: str) -> None:
        """Remember that the person allowed what `key` names, for the next time it's tried."""
        with self._lock:
            self._allowed_once.add(key)

    def use_allowed(self, key: str) -> bool:
        """Whether the person allowed what `key` names; asking uses it up."""
        with self._lock:
            if key not in self._allowed_once:
                return False
            self._allowed_once.remove(key)
            return True

    def register(
        self,
        cancel_fn: Callable[[], None],
        *,
        kind: str = "watcher",
        label: str | Callable[[], str] = "",
        fire_at: float | None = None,
        every: float = 0.0,
        restored: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> tuple[Watch, int]:
        """Register a pending wake-up or watcher. Returns ``(unregister, generation)``; see ``Watch``.

        Raises ``ValueError`` when the inbox is closed or the per-task cap is reached.
        """
        with self._lock:
            if self._closed:
                raise ValueError("task inbox is closed")
            if len(self._pending) >= self._max_pending:
                raise ValueError(f"too many pending wake-ups for this task (limit {self._max_pending})")
            wid = _next_watcher_id()
            gen = self._generation
            entry = self._pending[wid] = _WatcherEntry(
                id=wid,
                kind=kind,
                label=label,
                created_at=time.monotonic(),
                fire_at=fire_at,
                cancel=cancel_fn,
                every=every,
                restored=restored,
                meta=meta if meta is not None else {},
                since=time.time(),
            )
        self._notify_change()
        return Watch(self, entry, gen), gen

    def _forget(self, entry: _WatcherEntry) -> None:
        with self._lock:
            removed = self._pending.pop(entry.id, None) is not None
        if removed:
            self._notify_change()

    def _end(self, entry: _WatcherEntry, reason: str) -> bool:
        """Move a live monitor to the ended ones, and have the chat say so. False when it wasn't live any more."""
        with self._lock:
            if self._pending.pop(entry.id, None) is None:
                return False
            self._keep_ended_locked(entry, reason)
        if self._on_end is not None:
            try:
                self._on_end(self._monitor(entry))
            except Exception:
                # The line couldn't be printed: it's still listed as ended, and a failure still wakes the task
                pass
        self._notify_change()
        return True

    def _keep_ended_locked(self, entry: _WatcherEntry, reason: str) -> None:
        entry.ended = {"reason": reason, "at": time.time()}
        if entry.kind in MONITOR_KINDS:
            self._ended.append(entry)
            del self._ended[:-MAX_ENDED]

    def _monitor(self, entry: _WatcherEntry) -> Monitor:
        meta = entry.meta
        if entry.kind == "wakeup":
            label = entry.label() if callable(entry.label) else entry.label
            watches = {"note": meta.get("note") or label, "every": entry.every, "due_at": meta.get("due_at")}
        elif entry.kind == "session":
            watches = {"session": meta.get("session")}
        else:
            watches = {"process": meta.get("pid"), "command": clip_command(str(meta.get("command") or ""))}
            if entry.kind == "notify_on":
                watches["pattern"] = meta.get("pattern")
        return Monitor(entry.id, MONITOR_KINDS[entry.kind], watches, entry.since,
                       stop=lambda: self.cancel(entry.id), last_event=entry.last_event, ended=entry.ended)

    def monitors(self) -> list[Monitor]:
        """The task's monitors in the order they started: the live ones, and those that ended in this conversation."""
        with self._lock:
            entries = [*self._ended, *(e for e in self._pending.values() if e.kind in MONITOR_KINDS)]
        return [self._monitor(e) for e in sorted(entries, key=lambda e: e.created_at)]

    def add_shell(self, shell: Shell) -> None:
        """Keep a command that runs in the background, and tell the task's owner when it exits."""
        with self._lock:
            exited = [s for s in self._shells if not s.live]
            dropped = exited[: max(0, len(exited) - MAX_ENDED + 1)]
            self._shells = [s for s in self._shells if s not in dropped] + [shell]
        self._notify_change()
        threading.Thread(target=wait_for_exit, args=(shell, self._shell_exited), name=f"shell-{shell.id}",
                         daemon=True).start()

    def _shell_exited(self) -> None:
        with self._lock:
            closed = self._closed
        if not closed:
            self._notify_change()

    def shells(self) -> list[Shell]:
        """The task's background commands: the running ones, and those that exited in this conversation."""
        with self._lock:
            return list(self._shells)

    def schedule_wakeup(
        self,
        seconds: float,
        note: str,
        *,
        every: float = 0.0,
        restored: bool = False,
        due_at: float | None = None,
    ) -> str:
        """Arm a one-shot or recurring wake-up timer on this inbox. Returns the watcher ID."""
        delay = float(seconds)
        if delay <= 0 or delay > 86400:
            raise ValueError("seconds must be > 0 and at most 86400")
        interval = float(every or 0.0)
        if interval < 0 or interval > 86400:
            raise ValueError("every must be >= 0 and at most 86400")
        cleaned = note.strip()
        if not cleaned:
            raise ValueError("note must not be empty")

        cancelled = threading.Event()
        timer_ref: list[threading.Timer | None] = [None]
        watch_ref: list[Watch] = []
        gen_ref: list[int] = []
        wall_due = float(due_at) if due_at is not None else (time.time() + delay)
        meta: dict[str, Any] = {"note": cleaned, "due_at": wall_due, "every": interval}

        def _fire() -> None:
            try:
                _wake()
            except Exception as exc:
                watch_ref[0].fail(exc)

        def _wake() -> None:
            if cancelled.is_set():
                return
            watch = watch_ref[0]
            delivered = self.deliver(f"[automatic] wake-up: {cleaned}", generation=gen_ref[0])
            if not delivered or cancelled.is_set():
                watch()
                return
            watch.event("woke the task")
            if interval <= 0:
                watch.end("it fired")
                return
            next_mono = time.monotonic() + interval
            next_wall = time.time() + interval
            with self._lock:
                if self._closed or gen_ref[0] != self._generation or cancelled.is_set():
                    return
                if self._pending.get(entry.id) is None:
                    return
                entry.fire_at = next_mono
                entry.meta["due_at"] = next_wall
                new_timer = threading.Timer(interval, _fire)
                new_timer.daemon = True
                timer_ref[0] = new_timer
            self._notify_change()
            new_timer.start()

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        timer_ref[0] = timer

        def _cancel() -> None:
            cancelled.set()
            t = timer_ref[0]
            if t is not None:
                t.cancel()

        with self._lock:
            if self._closed:
                raise ValueError("task inbox is closed")
            if len(self._pending) >= self._max_pending:
                raise ValueError(f"too many pending wake-ups for this task (limit {self._max_pending})")
            wid = _next_watcher_id()
            gen = self._generation
            entry = self._pending[wid] = _WatcherEntry(
                id=wid,
                kind="wakeup",
                label=cleaned,
                created_at=time.monotonic(),
                fire_at=time.monotonic() + delay,
                cancel=_cancel,
                every=interval,
                restored=restored,
                meta=meta,
                since=time.time(),
            )

        watch_ref.append(Watch(self, entry, gen))
        gen_ref.append(gen)
        self._notify_change()
        timer.start()
        return wid

    def list_watchers(self, now: float | None = None) -> list[dict[str, Any]]:
        """Return a snapshot of pending watchers and scheduled wake-ups for this task."""
        t = time.monotonic() if now is None else now
        with self._lock:
            entries = list(self._pending.values())
        rows: list[dict[str, Any]] = []
        for e in entries:
            remaining = max(0.0, e.fire_at - t) if e.fire_at is not None else None
            lbl = e.label() if callable(e.label) else e.label
            rows.append({
                "id": e.id,
                "kind": e.kind,
                "label": lbl,
                "remaining": remaining,
                "every": e.every,
                "restored": e.restored,
            })
        return rows

    def _export_state_locked(self, wall: float, mono: float) -> dict[str, Any]:
        cutoff = mono - 3600.0
        entries = list(self._pending.values())
        turn_times = [wall - (mono - ts) for ts in self._auto_turn_times if ts > cutoff]
        auto_cost = round(self._auto_cost, 6)
        watchers: list[dict[str, Any]] = []
        for e in entries:
            lbl = e.label() if callable(e.label) else e.label
            if e.kind == "wakeup":
                due = e.meta.get("due_at")
                if not isinstance(due, (int, float)) and e.fire_at is not None:
                    due = wall + max(0.0, e.fire_at - mono)
                if isinstance(due, (int, float)):
                    item: dict[str, Any] = {
                        "kind": "wakeup",
                        "note": str(e.meta.get("note") or lbl),
                        "due_at": float(due),
                    }
                    if e.every > 0:
                        item["every"] = float(e.every)
                    watchers.append(item)
            elif e.kind == "session":
                watchers.append({"kind": "session", "session": str(e.meta.get("session") or "")})
            elif e.kind == "notify":
                watchers.append({
                    "kind": "notify",
                    "pid": str(e.meta.get("pid") or ""),
                    "command": str(e.meta.get("command") or lbl),
                })
            elif e.kind == "notify_on":
                watchers.append({
                    "kind": "notify_on",
                    "pid": str(e.meta.get("pid") or ""),
                    "command": str(e.meta.get("command") or lbl),
                    "pattern": str(e.meta.get("pattern") or ""),
                    "cooldown": float(e.meta.get("cooldown") or 30.0),
                })
        return {
            "watchers": watchers,
            "auto_turn_times": turn_times,
            "auto_cost": auto_cost,
            "questions": [q.question for q in self._questions.values()],
        }

    def export_state(
        self,
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """Serialize pending watchers, kept questions and automatic-work counters for session persistence."""
        wall = time.time() if now_wall is None else now_wall
        mono = time.monotonic() if now_mono is None else now_mono
        with self._lock:
            if self._closed and self._closed_snapshot is not None:
                return self._closed_snapshot
            return self._export_state_locked(wall, mono)

    def restore_auto_limits(
        self,
        state: dict[str, Any],
        *,
        now_wall: float | None = None,
        now_mono: float | None = None,
    ) -> None:
        """Restore saved automatic-work turn timestamps and dollar cost from a session entry."""
        if not isinstance(state, dict):
            return
        wall = time.time() if now_wall is None else now_wall
        mono = time.monotonic() if now_mono is None else now_mono
        cutoff_wall = wall - 3600.0
        raw_times = state.get("turn_times") or []
        restored_times: list[float] = []
        for ts in raw_times:
            if isinstance(ts, (int, float)) and ts > cutoff_wall:
                restored_times.append(mono - max(0.0, wall - float(ts)))
        raw_cost = state.get("cost")
        restored_cost = float(raw_cost) if isinstance(raw_cost, (int, float)) and raw_cost > 0 else 0.0
        with self._lock:
            self._auto_turn_times = restored_times
            self._auto_cost = restored_cost

    def cancel(self, watcher_id: str) -> bool:
        """Cancel one pending watcher or wake-up by its ID (e.g. ``w1``). A monitor stays listed as stopped."""
        with self._lock:
            entry = self._pending.pop(watcher_id, None)
            if entry is None:
                return False
            self._keep_ended_locked(entry, "stopped")
        try:
            entry.cancel()
        except Exception:
            pass
        self._notify_change()
        return True

    def deliver(self, text: str, generation: int | None = None) -> bool:
        """Deliver an automatic message to the task. Returns False if closed or superseded by cancel_all."""
        with self._lock:
            if self._closed:
                return False
            if generation is not None and generation != self._generation:
                return False
            deliver_fn = self._deliver
        deliver_fn(text)
        return True

    def withdraw(self, text: str) -> bool:
        """
        Take back a delivered message that no longer matters (a question that was answered). False when the task has
        already started on it, or its owner can't take messages back.
        """
        return self._withdraw is not None and self._withdraw(text)

    def cancel_all(self, *, close: bool = False) -> int:
        """
        Cancel all pending wake-ups/watchers, and clear what ended before them (monitors, and shells that exited).
        With ``close=True``, also reject future deliveries.
        """
        with self._lock:
            self._generation += 1
            if close:
                if not self._closed:
                    self._closed_snapshot = self._export_state_locked(time.time(), time.monotonic())
                self._closed = True
            entries = list(self._pending.values())
            self._pending.clear()
            shells = [s for s in self._shells if s.live]
            cleared = bool(self._ended) or len(shells) < len(self._shells)
            self._ended.clear()
            self._shells = shells
        for e in entries:
            try:
                e.cancel()
            except Exception:
                pass
        if not close and (entries or cleared):
            self._notify_change()
        return len(entries)


def current_inbox() -> TaskInbox | None:
    """Return the active task's inbox, or None outside an interactive terminal task."""
    return _inbox.get()


def require_inbox() -> TaskInbox:
    """Return the active task's inbox, or raise NoInbox when none is bound."""
    inbox = _inbox.get()
    if inbox is None:
        raise NoInbox()
    return inbox


@contextmanager
def with_inbox(inbox: TaskInbox | None) -> Iterator[None]:
    """Bind ``inbox`` for the duration of a request (None: no wake-up delivery available)."""
    token = _inbox.set(inbox)
    try:
        yield
    finally:
        _inbox.reset(token)


def require_spawner() -> TaskSpawner:
    """Return the active chat's task spawner, or raise NoTaskSpawner when none is bound."""
    spawner = _spawner.get()
    if spawner is None:
        raise NoTaskSpawner()
    return spawner


@contextmanager
def with_spawner(spawner: TaskSpawner | None) -> Iterator[None]:
    """Bind ``spawner`` for the duration of a request (None: task spawning unavailable)."""
    token = _spawner.set(spawner)
    try:
        yield
    finally:
        _spawner.reset(token)
