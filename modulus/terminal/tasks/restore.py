# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Bringing a saved session back: its tasks with their transcripts, the runs that hadn't ended, and the automatic work that
waited (/restart, --continue, --resume, /sessions). `_restore_tasks` has the steps in order.
"""

from __future__ import annotations

import contextvars
import os
import threading
import time
from typing import Any

from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from modulus.core.approvals.scope import from_dict, persons_words, with_scope
from modulus.core.resources.human import asking, question_summary, steering
from modulus.core.text import whole_number
from modulus.terminal.host import ChatHost
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.formatting import ACCENT, clip
from modulus.terminal.sessions import addressing
from modulus.terminal.sessions.reporting import answering_workers
from modulus.terminal.sessions.sent import MAX_TRIES, RESUMED_STATUSES, gave_up, put
from modulus.terminal.tasks.task import Task, TaskConsole, clip_title


def _saved(item: dict[str, Any], key: str, kind: type) -> Any:
    """What a saved task has under `key`, or an empty `kind` when that's missing or something else."""
    value = item.get(key)
    return value if isinstance(value, kind) else kind()


class RestoreMixin(ChatHost):
    """Mixin for TerminalChat: what a session had when it was left."""

    def _restore_tasks(self) -> None:
        """Restore all tasks of this session with their transcripts, and resume its unfinished runs."""
        self._restore_link()
        self._announce_restart(again=True)
        with self._input_lock:
            # With another session chosen, the wake-ups that waited in the last one are over; messages go along
            for task in self.tasks.tasks.values():
                for text in task.held.take()[1]:
                    put(task, text)
        saved = self._restore_saved_tasks()
        runs = self._runs_by_conversation()
        self._add_unsaved_tasks(runs, saved)

        with self._input_lock:
            tasks = sorted(self.tasks.tasks.values(), key=lambda t: t.id)
        if not self._piped:
            self.sent.restore({conversation: records[0] for conversation, records in runs.items()}, RESUMED_STATUSES)
        resumed = 0
        for task in tasks:
            if self._piped and task.id != 1:
                continue
            records = runs.get(task.session_id, [])
            self._rebuild_task_transcript(task, records)
            if records and records[0].status == "done":
                self._show_done(task, records)
            elif records and records[0].status in RESUMED_STATUSES:
                resumed += self._resume_run(task, records[0])
        if resumed:
            self.console.print(Text("  Use /task to switch tasks, or keep chatting normally.", style="dim"))

        # What automatic turns asked and the person never saw. Only its text is saved, not what a yes would allow
        for task in tasks:
            for question in _saved(saved.get(task.id, {}), "questions", list):
                TaskConsole(self, task).print(Text(
                    f"  Asked while you were away, and not answered before modulus closed: {question_summary(str(question))}"
                    "\n  Tell the agent if it should still go ahead: it asks again.", style="yellow"))
        if not self._piped and any([self._restore_automatic_work(task, saved.get(task.id, {})) for task in tasks]):
            self._save_session_tasks()

    def _restore_link(self) -> None:
        """The session this one reports to: the one it was started with, else the one that was saved."""
        from modulus.core.sessions.reports import circle
        from modulus.core.sessions.store import record_session, session_reports_to

        name, folder = getattr(self.deployment, "name", ""), os.environ.get("MODULUS_CWD") or os.getcwd()
        if name and self.reports_to:
            record_session(name, folder, self.conversation, reports_to=self.reports_to)
        elif name:
            self.reports_to = session_reports_to(name, folder, self.conversation)
        if self.reports_to and (why := circle(self.session_id, self.reports_to)):
            # The sessions above it changed since the link was saved
            self.reports_to = None
            if name:
                record_session(name, folder, self.conversation, reports_to="")
            self.console.print(Text(f"  This session no longer reports to another one: {why}. Its questions and results "
                                    "stay here.", style="yellow"))

    # ---------- the tasks ----------

    def _restore_saved_tasks(self) -> dict[int, dict[str, Any]]:
        """Bring back the tasks in the session's saved list, and return what was saved of each, by its number."""
        from modulus.core.sessions.store import session_tasks

        name, folder = getattr(self.deployment, "name", ""), os.environ.get("MODULUS_CWD") or os.getcwd()
        saved: dict[int, dict[str, Any]] = {}
        for item in session_tasks(name, folder, self.conversation) if name else ():
            try:
                task_id = int(item["id"])
            except (KeyError, TypeError, ValueError):
                continue
            if not self._piped or task_id == 1:
                saved[task_id] = item
                self._restore_saved_task(task_id, item)
        return saved

    def _restore_saved_task(self, task_id: int, item: dict[str, Any]) -> None:
        title = str(item.get("title") or "")
        requests = [
            {"started": float(r["started"]), "text": str(r.get("text") or "")}
            for r in item.get("requests") or []
            if isinstance(r, dict) and isinstance(r.get("started"), (int, float))
        ]
        with self._input_lock:
            self.tasks.next_id = max(self.tasks.next_id, task_id + 1)
            task = self.tasks.tasks.setdefault(task_id, Task(task_id))
            task.title = task.title or title
            task.session_id = str(item.get("session_id")
                                  or (self.conversation if task_id == 1 else f"{self.conversation}-p{task_id}"))
            task.requests = task.requests or requests
            task.scope = from_dict(item.get("scope"))
            task.brief = addressing.saved_brief(self, item)
            task.said = [s for s in _saved(item, "said", list) if isinstance(s, str)]
            task.left_behind = task.left_behind or str(item.get("left_behind") or "")

    def _runs_by_conversation(self) -> dict[str, list[Any]]:
        """The records of this flow's runs, by the conversation they're in, the latest first."""
        store = getattr(self.deployment, "run_store", None)
        runs: dict[str, list[Any]] = {}
        for record in store.list() if store is not None else ():
            if conversation := str(record.data.get("session_id") or ""):
                runs.setdefault(conversation, []).append(record)
        return runs

    def _add_unsaved_tasks(self, runs: dict[str, list[Any]], saved: dict[int, dict[str, Any]]) -> None:
        """
        Add a task for each /parallel conversation of this session that has runs and isn't in its task list. One missing
        from a list that was saved was dismissed: its finished runs don't bring it back, only an unfinished one, which
        still needs resuming.
        """
        prefix = f"{self.conversation}-p"
        for conversation, records in runs.items():
            if self._piped or not conversation.startswith(prefix):
                continue
            task_id = whole_number(conversation.removeprefix(prefix))
            if task_id is None:
                continue
            with self._input_lock:
                self.tasks.next_id = max(self.tasks.next_id, task_id + 1)
                dismissed = bool(saved) and task_id not in saved and records[0].status not in RESUMED_STATUSES
                if task_id not in self.tasks.tasks and not dismissed:
                    title = clip_title(records[0].describe().get("text") or "")
                    self.tasks.tasks[task_id] = Task(task_id, title=title, session_id=conversation)

    def _rebuild_task_transcript(self, task: Task, records: list[Any]) -> None:
        """Rebuild a task's transcript from its conversation memory, or without one from its run records."""
        # Once per task. Not "when its transcript is empty": the focused task's transcript already holds the
        # banner when the session is restored, and its history was left out while the other tasks got theirs
        if task.history_restored:
            return
        task.history_restored = True
        exchanges = self._remembered(task)
        if not exchanges:
            ordered = sorted(records, key=lambda r: float(r.data.get("started") or r.data.get("created") or 0.0))
            exchanges = [(str(r.data.get("text") or ""), str(r.data.get("output") or "") if r.status == "done" else "")
                         for r in ordered]
        console = TaskConsole(self, task)
        for asked, reply in exchanges:
            if asked := persons_words(asked):
                console.print(Text.assemble(("> ", "bold " + ACCENT), (asked, "")))
            if reply:
                grid = Table.grid(padding=(0, 1))
                grid.add_column(width=1, no_wrap=True)
                grid.add_column()
                grid.add_row(Text("⏺", style=f"bold {ACCENT}"), Markdown(reply))
                console.print(grid)

    def _remembered(self, task: Task) -> list[tuple[str, str]]:
        """The requests and replies its agents' memories have of a task, each once, in order."""
        turns: dict[tuple[float, str, str], None] = {}
        for agent, memories in (getattr(self.deployment, "memories", None) or {}).items():
            for memory in memories.values() if isinstance(memories, dict) else ():
                for turn in memory.history(task.session_id, agent) if hasattr(memory, "history") else ():
                    turns[(float(getattr(turn, "at", 0.0)), str(getattr(turn, "user", "")),
                           str(getattr(turn, "reply", "")))] = None
        return [(user, reply) for _, user, reply in sorted(turns, key=lambda turn: turn[0])]

    # ---------- its runs ----------

    def _show_done(self, task: Task, records: list[Any]) -> None:
        """Show a task whose last run had ended as done, with what it took."""
        last = records[0].data
        started, finished = last.get("started"), last.get("finished") or last.get("updated")
        timed = isinstance(started, (int, float)) and isinstance(finished, (int, float)) and finished > started
        with self._input_lock:
            if task.status == "idle":
                task.status = task.doing = "done"
                task.elapsed = float(finished) - float(started) if timed else None
                task.result = str(last.get("output") or "")
            # What the task spent before the restart, for the task list
            spent = sum(float(r.data.get("cost") or 0.0) for r in records)
            task.spent["cost"] = max(float(task.spent.get("cost") or 0.0), spent)

    def _resume_run(self, task: Task, record: Any) -> bool:
        """Go on with a task's unfinished run in a thread of its own. False when it isn't resumed."""
        with self._input_lock:
            if task.status in ("running", "waiting") or task.thread is not None:
                return False
        if gave_up(record):
            self.console.print(Text(
                f"  Task #{task.id} isn't resumed: the session ended {MAX_TRIES} times while it ran. To go on with it, "
                "send it a message", style="yellow"))
            return False
        event = self.deployment.new_event(record.data.get("node") or self.node)
        if not self._limit(event):
            return False
        if record.status == "interrupted":
            record.set(restarts=int(record.data.get("restarts") or 0) + 1)
        asked = record.describe().get("text") or task.title
        activity = Activity(TaskConsole(self, task), show_thinking=self.show_thinking)
        with self._input_lock:
            if not task.title and asked:
                task.title = clip_title(asked)
            task.status = "running"
            task.event = event
            task.started = time.monotonic()
            task.doing = "resuming"
            task.activity = activity
            self.sent.resumes(task, record.id)
            self._request_began(task, asked)
            task.spent["cost"] = max(float(task.spent.get("cost") or 0.0), float(record.data.get("cost") or 0.0))
        task.steer_now.clear()
        # The deployment is this one also when the files are loaded again before the thread begins
        thread = threading.Thread(
            target=self._run_resumed,
            args=(task, record.id, event, activity, self.deployment, self._make_task_asker(task), contextvars.copy_context()),
            name=f"modulus-task-{task.id}", daemon=True)
        with self._input_lock:
            task.thread = thread
        thread.start()
        self.console.print(Text(f"  ⏺ [task #{task.id}] resumed: {clip(asked, 100)}", style="cyan"))
        return True

    def _run_resumed(self, task: Task, run: str, event: Any, activity: Activity, deployment: Any, ask: Any,
                     context: contextvars.Context) -> None:
        """The thread of a resumed run, until its outcome is told."""
        from modulus.core.resources.inbox import with_inbox

        inbox = self._ensure_task_inbox(task) if self._on_inbox_deliver is not None else None

        def resume() -> None:
            with (asking(ask), steering(lambda: self._drain_task_interjections(task), task.steer_now),
                  answering_workers(self, task), with_inbox(inbox), self._session_context(task.id),
                  with_scope(task.scope, task.said), self._briefed(task, event, resumed=True)):
                deployment.resume(run, self._noting_merge(task, activity.on_event), event)

        try:
            context.run(resume)
        except Exception as e:
            event.error = {"message": str(e)}
        with self._input_lock:
            task.activity = None
            task.event = None
        self._settle(task, event)
        self.sent.ended(task)
        self._count(activity, task=task)
        self._push_done(task, self._publish_task_done(task, cost=activity.cost, by_agent=activity.cost_by_agent,
                                                      questions=activity.questions))
        if self.reporting is not None:
            self.reporting.turn_ended(task, ok=task.status not in ("error", "idle", "stopped"),
                                      failed=task.status == "error")

    # ---------- its automatic work ----------

    def _restore_automatic_work(self, task: Task, item: dict[str, Any]) -> bool:
        """Restore a task's limits on automatic turns, what they held back and its watchers. False without any."""
        limits, held, watchers = _saved(item, "auto_limits", dict), _saved(item, "held", list), _saved(item, "watchers", list)
        if not limits and not held and not watchers:
            return False
        now, inbox = time.time(), self._ensure_task_inbox(task)
        if limits:
            inbox.restore_auto_limits(limits, now_wall=now)
        with self._input_lock:
            task.held.load(held)
        lost: set[str] = set()      # processes whose end was told: one can have two watchers
        for watcher in watchers:
            kind = watcher.get("kind") if isinstance(watcher, dict) else None
            if kind == "wakeup":
                _restore_wakeup(inbox, watcher, now)
            elif kind == "session":
                inbox.deliver(f"[automatic] your watch on session {str(watcher.get('session') or '')[:8]} ended when "
                              "modulus restarted: it no longer wakes you, so start it again if you still need it")
            elif kind in ("notify", "notify_on"):
                pid = str(watcher.get("pid") or "").strip()
                if pid not in lost:
                    inbox.deliver(_lost_process(pid, watcher))
                if pid:
                    lost.add(pid)
        return True


def _restore_wakeup(inbox: Any, watcher: dict[str, Any], now: float) -> None:
    """Schedule a saved wake-up again, or deliver it when its time has passed."""
    note, due_at = str(watcher.get("note") or "").strip(), watcher.get("due_at")
    every = float(watcher.get("every") or 0.0)
    if not note or not isinstance(due_at, (int, float)):
        return
    remaining = float(due_at) - now
    if remaining > 0:
        inbox.schedule_wakeup(remaining, note, every=every, restored=True, due_at=float(due_at))
        return
    # One unit is enough here, where duration() has two
    overdue = f"{round(-remaining / 60)}m" if remaining <= -60 else f"{max(1, round(-remaining))}s"
    inbox.deliver(f"[automatic] wake-up: {note} (overdue by {overdue}, modulus was closed)")
    if every > 0:
        inbox.schedule_wakeup(every, note, every=every, restored=True)


def _lost_process(pid: str, watcher: dict[str, Any]) -> str:
    """What a task is told of a background process that ended with the chat."""
    command, log = (str(watcher.get(key) or "").strip() for key in ("command", "log"))
    seen = f"; what it printed until then is in {log}" if log and os.path.exists(log) else ""
    return (f"[automatic] background {pid or 'process'} ({command}) was running when modulus quit "
            f"and is gone{seen}; restart it if it's still needed")
