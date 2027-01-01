# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Background tasks: the selection in the task list, and the /parallel, /hooks and /watchers commands."""

from __future__ import annotations

import contextvars
import threading
import time
from typing import Any

from rich.text import Text

from modulus.core.resources.human import question_summary
from modulus.core.text import whole_number
from modulus.terminal.host import ChatHost
from modulus.terminal.screen.formatting import ACCENT, clip, duration
from modulus.terminal.sessions.reporting import next_queued
from modulus.terminal.tasks.task import Task, TaskConsole, clip_title


class TaskRunnerMixin(ChatHost):
    """Mixin for TerminalChat: task selection, /parallel, /hooks and /watchers."""

    def _task_ids(self) -> list[int]:
        """Sorted IDs of all tasks in this session."""
        return sorted(self.tasks.tasks)

    def _select_task(self, delta: int) -> bool:
        """Move task selection in the bottom strip by delta (+1 down, -1 up)."""
        with self._input_lock:
            ids = self._task_ids()
            if not ids:
                self._selected_task = None
                return False
            cur = self._selected_task
            if cur not in ids:
                self._selected_task = ids[0] if delta > 0 else ids[-1]
                return True
            idx = ids.index(cur)
            nxt = idx + delta
            if nxt < 0 or nxt >= len(ids):
                self._selected_task = None
                return False
            self._selected_task = ids[nxt]
            return True

    def _stop_selected_task(self) -> bool:
        """Stop the currently selected task if it is running or waiting."""
        with self._input_lock:
            tid = self._selected_task
            task = self.tasks.tasks.get(tid) if tid is not None else None
        return task is not None and self._stop_task(task)

    def _stop_task(self, task: Task) -> bool:
        """Stop a task if it is running or waiting."""
        with self._input_lock:
            if task.status not in ("running", "waiting"):
                return False
            event = task.event
            task.status = "stopped"
            task.elapsed = time.monotonic() - task.started
            task.doing = "stopped"
        if event is not None:
            if hasattr(event, "stop"):
                event.stop()
            else:
                event.cancel.set()
        return True

    def _dismiss_selected_task(self) -> bool:
        """Remove the currently selected finished task from the list."""
        with self._input_lock:
            tid = self._selected_task
            task = self.tasks.tasks.get(tid) if tid is not None else None
            if tid is None or task is None or task.status in ("running", "waiting") or len(self.tasks.tasks) <= 1:
                return False
            old_ids = sorted(self.tasks.tasks)
            idx = old_ids.index(tid) if tid in old_ids else 0
            self.tasks.dismiss(tid)
            ids = sorted(self.tasks.tasks)
            self._selected_task = ids[min(idx, len(ids) - 1)] if ids else None
        self._dismissed([task])
        return True

    def _dismissed(self, tasks: list[Task]) -> None:
        """Settle what waited for tasks that are gone from the list, tell their coordinator, and save the list."""
        for task in tasks:
            self.sent.dismissed(task)
            self._tell_dismissed(task)
        self._save_session_tasks()

    def _next_queued(self, task: Task) -> str | None:
        """The next message for a background task's thread, or None when it's over: then the coordinator is told."""
        with self._input_lock:
            text = next_queued(self, task) if task.status != "stopped" else None
            if text is not None:
                return text
            notice = self._idle_notice(task)
        if notice is not None:
            self._push_idle(task, notice)
        return None

    # ---------- /parallel ----------

    def parallel_command(self, raw_arg: str) -> None:
        """/parallel <prompt>: run an independent task in the background (full-screen chat)."""
        arg = raw_arg.strip()
        if self._piped:
            style = "dim" if not arg else "yellow"
            self.console.print(
                Text("  /parallel needs the full-screen chat: piped input runs one task at a time.", style=style)
            )
            return
        if not arg:
            self._list_tasks()
            return

        parts = arg.split()
        sub = parts[0].lower()
        if sub in ("stop", "cancel"):
            self._stop_tasks(parts[1].lstrip("#") if len(parts) > 1 else "")
        elif sub == "clear":
            self._clear_finished_tasks()
        elif sub.startswith("#") and len(parts) == 1 and (tid := whole_number(sub[1:])) is not None:
            self._show_task(tid)
        elif sub == "view" and len(parts) == 2 and (tid := whole_number(parts[1].lstrip("#"))) is not None:
            self._show_task(tid)
        else:
            self._start_task(arg)

    def _list_tasks(self) -> None:
        with self._input_lock:
            tasks = sorted(self.tasks.tasks.values(), key=lambda t: t.id)
        if not tasks:
            self.console.print(Text("  No tasks. Use /parallel <prompt> to start one.", style="dim"))
        for t in tasks:
            status, active = t.status, t.status in ("running", "waiting")
            elapsed = time.monotonic() - t.started if active and t.started else t.elapsed
            style = "cyan" if active else ("green" if status == "done" else "red")
            icon = "⏺" if active or status == "done" else "✕"
            doing = f" · {t.doing}" if active and t.doing else ""
            time_part = f" {duration(elapsed)}" if elapsed is not None else ""
            self.console.print(
                Text(f"  {icon} #{t.id} [{status}{time_part}{doing}] {clip(t.title or '(untitled)', 72)}", style=style)
            )

    def _stop_tasks(self, which: str) -> None:
        """Stop the task with this number, or with "" or "all" every one."""
        with self._input_lock:
            tasks = list(self.tasks.tasks.values())
        stopped = sum(self._stop_task(t) for t in tasks if which in ("", "all", str(t.id)))
        self.console.print(Text(f"  Stopped {stopped} task{'s' if stopped != 1 else ''}" if stopped
                                else "  No running task matched.", style="dim"))

    def _clear_finished_tasks(self) -> None:
        with self._input_lock:
            gone = [t for tid, t in self.tasks.tasks.items() if t.status not in ("running", "waiting") and tid != 1]
            for t in gone:
                self.tasks.dismiss(t.id)
        self._dismissed(gone)
        self.console.print(Text(f"  Cleared {len(gone)} finished task{'s' if len(gone) != 1 else ''}", style="dim"))

    def _show_task(self, task_id: int) -> None:
        with self._input_lock:
            task = self.tasks.tasks.get(task_id)
        if task is None:
            self.console.print(Text(f"  No task #{task_id}", style="yellow"))
            return
        self.tasks.focus(task_id)
        if self._textual_app is not None:
            self._textual_app.focus_task(task_id)

    def _start_task(self, prompt: str) -> None:
        """Start a task with this request, in a thread of its own."""
        with self._input_lock:
            task = self.tasks.new(clip_title(prompt))
            task.status = "running"
            task.started = time.monotonic()
            task.doing = "starting"
        self._save_session_tasks()
        TaskConsole(self, task).print(Text.assemble(("> ", "bold " + ACCENT), (prompt, "")))
        thread = threading.Thread(target=self._run_task, args=(task, prompt, contextvars.copy_context()),
                                  name=f"modulus-task-{task.id}", daemon=True)
        with self._input_lock:
            task.thread = thread
        thread.start()
        self.console.print(Text(f"  ⏺ [task #{task.id}] started: {clip(prompt, 100)}", style="cyan"))

    def _run_task(self, task: Task, prompt: str, context: contextvars.Context) -> None:
        """A background task's thread: its request, and then the messages that are queued for it."""
        try:
            context.run(self.run_request, task, prompt)
            while (text := self._next_queued(task)) is not None:
                self._print_queued(task, text)
                expanded = self._pastes.expand(text).strip()
                if expanded and not context.run(self.handle, expanded, task=task) and self._textual_app is not None:
                    try:
                        self._textual_app.call_from_thread(self._textual_app._begin_quit)
                    except Exception:
                        pass
                    return
        except Exception as e:
            elapsed = time.monotonic() - task.started
            with self._input_lock:
                if task.status in ("running", "waiting", "idle"):
                    task.status = "error"
                    task.elapsed = elapsed
                    task.error = str(e)
                    task.doing = "error"
            if getattr(self.reports, "_last_state", None) in ("working", "blocked"):
                self._update_task_reports()
        finally:
            if self._textual_app is not None:
                self._textual_app.refresh_soon()

    def _print_queued(self, task: Task, text: str) -> None:
        """Show a message that a background task goes on with, as the person's own or as an automatic one."""
        from modulus.core.resources.inbox import is_automatic

        if not text.strip():
            return
        if is_automatic(text):
            shown = Text("auto> " + "\n      ".join(text.splitlines()), style="dim cyan")
        else:
            shown = Text("> " + "\n  ".join(text.splitlines()), style="bold")
        TaskConsole(self, task).print(shown)

    # ---------- /hooks and /watchers ----------

    def hooks_command(self) -> None:
        """Implement /hooks: every loaded hook, where it came from, and whether it may run."""
        from modulus.core.hooks import HookSet
        # Limit: this reads the workspace of the chat's own folder, which can differ from the focused
        # task's when that task runs in its own worktree.
        hooks = HookSet.for_project(".")
        rows = hooks.listing()
        if not rows:
            self.console.print(Text("  No hooks. Add [[hook]] tables to hooks.toml or .modulus/hooks.toml.", style="dim"))
        for row in rows:
            state = "approved" if row["approved"] else "not approved"
            match = f" {row['match']}" if row["match"] else ""
            self.console.print(Text(f"  {row['event']}{match}  {row['command']}  ({row['source']}, {state})"))
        for problem in hooks.problems():
            self.console.print(Text(f"  {problem}", style="yellow"))

    def watchers_command(self, raw_arg: str) -> None:
        """Implement /watchers, /watchers ask, /watchers stop <id>, and /watchers stop all."""
        parts = raw_arg.split()
        sub = parts[0].lower() if parts else ""
        with self._input_lock:
            tasks = [self.tasks.tasks[k] for k in sorted(self.tasks.tasks)]

        if sub == "ask":
            kept = [t.id for t in tasks if t.inbox is not None and t.inbox.kept_questions()]
            for t in tasks:
                self.put_kept_questions(t, again=True)
            where = ", ".join(f"#{n}" for n in kept)
            said = (f"Questions are waiting in task {where}: answer them there, once it's idle." if kept
                    else "No questions are waiting for you.")
        elif sub in ("stop", "cancel"):
            said = self._stop_watchers(tasks, parts[1]) if len(parts) > 1 else "Usage: /watchers stop <id|all>"
        else:
            # Every one of them: each prints its own
            said = "" if any([self._list_watchers(t) for t in tasks]) else "No active watchers or scheduled wake-ups."
        if said:
            self.console.print(Text(f"  {said}", style="dim"))

    def _stop_watchers(self, tasks: list[Task], which: str) -> str:
        """Stop the watcher with this id, or "all" of them, and return what to say of it."""
        if which.lower() != "all":
            stopped = next((t.id for t in tasks if t.inbox is not None and t.inbox.cancel(which)), None)
            return (f"No watcher matched {which!r}." if stopped is None
                    else f"Cancelled watcher {which} on task #{stopped}.")
        count = 0
        for t in tasks:
            if t.inbox is not None:
                # One at a time: the task is told that a watch on a session is over
                count += sum(t.inbox.cancel(m.id) for m in t.inbox.monitors() if m.live and m.kind == "session")
                count += t.inbox.cancel_all()
        return f"Stopped {count} watcher(s)."

    def _list_watchers(self, task: Task) -> bool:
        """Print what can wake a task, and what its automatic turns ran into or asked. False when there's nothing."""
        inbox, refusals = task.inbox, list(task.auto_refusals)
        watchers = inbox.list_watchers() if inbox is not None else []
        ended = [m for m in inbox.monitors() if not m.live] if inbox is not None else []
        paused = inbox.check_auto_limit() if inbox is not None else None
        questions = inbox.kept_questions() if inbox is not None else []
        if not watchers and not ended and not paused and not refusals and not questions:
            return False
        header = Text.assemble((f"  Task #{task.id}", "bold " + ACCENT), (f"  {task.title}", "dim"))
        if paused:
            waits = f", {len(task.held.items)} waiting" if task.held else ""
            header.append(f"  [paused: {paused}{waits}]", style="yellow")
        self.console.print(header)
        for w in watchers:
            self.console.print(_watcher_line(w))
        for m in ended:
            self.console.print(Text(f"    {m.id}  {m.name} ended {_ago(m.ended['at'])}: {m.ended['reason']}", style="dim"))
        for r in refusals[-5:]:
            self.console.print(Text(f"    {r}", style="yellow"))
        for q in questions:
            asked_for = f", for: {clip(q.request, 60)}" if q.request else ""
            self.console.print(Text.assemble(
                ("    question  ", "yellow"), (question_summary(q.question), ""),
                (f"  (asked {_ago(q.asked_at)}{asked_for}; /watchers ask)", "dim")))
        return True


def _watcher_line(watcher: dict[str, Any]) -> Text:
    tags: list[str] = []
    if watcher["remaining"] is not None:
        tags.append(f"{duration(watcher['remaining'])} left")
    if watcher.get("every"):
        tags.append(f"every {duration(watcher['every'])}")
    if watcher.get("restored"):
        tags.append("restored")
    tagged = f" ({', '.join(tags)})" if tags else ""
    return Text.assemble(("    ", ""), (watcher["id"], "bold"), (f"  {watcher['kind']}{tagged}  ", "dim"),
                         (watcher["label"] or "(no label)", ""))


def _ago(at: float) -> str:
    return f"{duration(max(0.0, time.time() - at))} ago"
