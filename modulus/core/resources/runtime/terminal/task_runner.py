# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Background task execution, /parallel command, and session task restore."""

from __future__ import annotations

import contextvars
import os
import threading
import time
from typing import Any

from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from modulus.core.resources.human import asking, question_summary, steering
from modulus.core.resources.runtime.terminal import addressing
from modulus.core.resources.runtime.terminal.activity import Activity
from modulus.core.resources.runtime.terminal.formatting import ACCENT, clip, duration
from modulus.core.resources.runtime.terminal.host import ChatHost
from modulus.core.resources.runtime.terminal.reporting import answering_workers, next_queued
from modulus.core.resources.runtime.terminal.sent import MAX_TRIES, gave_up, put
from modulus.core.resources.runtime.terminal.task import Task, _clip_title, _TaskConsole
from modulus.core.scope import from_dict, persons_words, with_scope

# Runs that restoring a session carries on
RESUMED_STATUSES = ("interrupted", "paused", "failed")


class TaskRunnerMixin(ChatHost):
    """Mixin for TerminalChat: task selection, /parallel, and session restore."""

    def _task_ids(self) -> list[int]:
        """Sorted IDs of all tasks in this session."""
        return sorted(self.tasks.tasks)

    def _select_task(self, delta: int) -> bool:
        """Move task selection in the bottom strip by delta (+1 down, -1 up)."""
        with self._input_lock:
            ids = sorted(self.tasks.tasks)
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
            if task is None or task.status not in ("running", "waiting"):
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
        self.sent.dismissed(task)
        self._tell_dismissed(task)
        self._save_session_tasks()
        return True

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

    def parallel_command(self, raw_arg: str) -> None:
        """/parallel <prompt>: run an independent task in the background (full-screen chat)."""
        arg = raw_arg.strip()
        if getattr(self, "_in_legacy_loop", False) or os.environ.get("MODULUS_TUI_LEGACY", "").lower() in ("1", "true", "yes"):
            # Legacy loop (MODULUS_TUI_LEGACY=1, piped stdin, -p) is single-task only.
            style = "dim" if not arg else "yellow"
            self.console.print(
                Text("  /parallel needs the full-screen chat (remove MODULUS_TUI_LEGACY=1).", style=style)
            )
            return

        if not arg:
            with self._input_lock:
                items = sorted(self.tasks.tasks.values(), key=lambda t: t.id)
            if not items:
                self.console.print(Text("  No tasks. Use /parallel <prompt> to start one.", style="dim"))
                return
            for t in items:
                status = t.status
                elapsed: float | None = (
                    time.monotonic() - t.started
                    if status in ("running", "waiting") and t.started
                    else t.elapsed
                )
                style = "cyan" if status in ("running", "waiting") else ("green" if status == "done" else "red")
                icon = "⏺" if status in ("running", "waiting", "done") else "✕"
                title = clip(t.title or "(untitled)", 72)
                doing = f" · {t.doing}" if status in ("running", "waiting") and t.doing else ""
                time_part = f" {duration(elapsed)}" if elapsed is not None else ""
                self.console.print(
                    Text(f"  {icon} #{t.id} [{status}{time_part}{doing}] {title}", style=style)
                )
            return

        parts = arg.split()
        sub = parts[0].lower()

        if sub in ("stop", "cancel"):
            target = parts[1].lstrip("#") if len(parts) > 1 else ""
            stopped = 0
            with self._input_lock:
                items = list(self.tasks.tasks.values())
            for t in items:
                if target not in ("", "all") and str(t.id) != target:
                    continue
                if t.status in ("running", "waiting"):
                    ev = t.event
                    if ev is not None:
                        if hasattr(ev, "stop"):
                            ev.stop()
                        else:
                            ev.cancel.set()
                    with self._input_lock:
                        t.status = "stopped"
                        t.elapsed = time.monotonic() - t.started
                        t.doing = "stopped"
                    stopped += 1
            if stopped:
                self.console.print(Text(f"  Stopped {stopped} task{'s' if stopped != 1 else ''}", style="dim"))
            else:
                self.console.print(Text("  No running task matched.", style="dim"))
            return

        if sub == "clear":
            with self._input_lock:
                doomed = [
                    tid for tid, t in self.tasks.tasks.items()
                    if t.status not in ("running", "waiting") and tid != 1
                ]
                gone = [self.tasks.tasks[tid] for tid in doomed]
                for tid in doomed:
                    self.tasks.dismiss(tid)
                removed = len(doomed)
            for t in gone:
                self.sent.dismissed(t)
                self._tell_dismissed(t)
            self._save_session_tasks()
            self.console.print(
                Text(f"  Cleared {removed} finished task{'s' if removed != 1 else ''}", style="dim")
            )
            return

        if (sub.startswith("#") and sub[1:].isdigit() and len(parts) == 1) or (
            sub == "view" and len(parts) == 2 and parts[1].lstrip("#").isdigit()
        ):
            tid = int(sub[1:]) if sub.startswith("#") else int(parts[1].lstrip("#"))
            with self._input_lock:
                task = self.tasks.tasks.get(tid)
            if task is None:
                self.console.print(Text(f"  No task #{tid}", style="yellow"))
                return
            self.tasks.focus(tid)
            if self._textual_app is not None:
                self._textual_app.focus_task(tid)
            return

        prompt = arg
        with self._input_lock:
            task = self.tasks.new(_clip_title(prompt))
            tid = task.id
            task.status = "running"
            task.started = time.monotonic()
            task.doing = "starting"
        self._save_session_tasks()
        _TaskConsole(self, task).print(Text.assemble(("> ", "bold " + ACCENT), (prompt, "")))
        ctx = contextvars.copy_context()

        def _worker() -> None:
            try:
                ctx.run(self.run_request, task, prompt)
                while True:
                    next_text = self._next_queued(task)
                    if next_text is None:
                        break
                    if next_text.strip():
                        from modulus.core.resources.inbox import is_automatic

                        q_lines = next_text.splitlines() or [next_text]
                        if is_automatic(next_text):
                            _TaskConsole(self, task).print(
                                Text("auto> " + "\n      ".join(q_lines), style="dim cyan")
                            )
                        else:
                            _TaskConsole(self, task).print(Text("> " + "\n  ".join(q_lines), style="bold"))
                    next_expanded = self._pastes.expand(next_text).strip()
                    if next_expanded:
                        keep_going = ctx.run(self.handle, next_expanded, task=task)
                        if not keep_going and self._textual_app is not None:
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
                return
            finally:
                if self._textual_app is not None:
                    try:
                        self._textual_app.post_message(self._textual_app._RefreshBottom())
                    except Exception:
                        pass

        thread = threading.Thread(target=_worker, name=f"modulus-task-{tid}", daemon=True)
        with self._input_lock:
            task.thread = thread
        thread.start()
        self.console.print(Text(f"  ⏺ [task #{tid}] started: {clip(prompt, 100)}", style="cyan"))

    def start_agent_task(self, prompt: str, title: str = "", parent_task_id: int | None = None) -> int:
        """Spawn a background task started by an agent, without stealing focus. Returns its task ID."""
        cleaned = prompt.strip()
        if not cleaned:
            raise ValueError("prompt must not be empty")
        _, _, max_agent_tasks = self._auto_limits()
        with self._input_lock:
            running_agent_tasks = sum(
                1 for t in self.tasks.tasks.values()
                if t.started_by_task is not None and t.status in ("running", "waiting")
            )
            if max_agent_tasks > 0 and running_agent_tasks >= max_agent_tasks:
                raise ValueError(f"too many agent-started tasks running at once (limit {max_agent_tasks})")
            parent_id = parent_task_id if parent_task_id is not None else self.tasks.focused
            task_title = title.strip() or _clip_title(cleaned)
            task = self.tasks.new(task_title)
            task.started_by_task = parent_id
            task.started_prompt = cleaned
            task.status = "running"
            task.started = time.monotonic()
            task.doing = "starting"

        marked_prompt = f"[agent-started from task #{parent_id}] {cleaned}"
        self._save_session_tasks()
        _TaskConsole(self, task).print(
            Text.assemble((f"agent #{parent_id}> ", "bold magenta"), (cleaned, ""))
        )
        ctx = contextvars.copy_context()

        def _worker() -> None:
            try:
                ctx.run(self.run_request, task, marked_prompt)
                while True:
                    next_text = self._next_queued(task)
                    if next_text is None:
                        break
                    if next_text.strip():
                        from modulus.core.resources.inbox import is_automatic

                        q_lines = next_text.splitlines() or [next_text]
                        if is_automatic(next_text):
                            _TaskConsole(self, task).print(
                                Text("auto> " + "\n      ".join(q_lines), style="dim cyan")
                            )
                        else:
                            _TaskConsole(self, task).print(Text("> " + "\n  ".join(q_lines), style="bold"))
                    next_expanded = self._pastes.expand(next_text).strip()
                    if next_expanded:
                        keep_going = ctx.run(self.handle, next_expanded, task=task)
                        if not keep_going and self._textual_app is not None:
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
                return
            finally:
                if self._textual_app is not None:
                    try:
                        self._textual_app.post_message(self._textual_app._RefreshBottom())
                    except Exception:
                        pass

        thread = threading.Thread(target=_worker, daemon=True, name=f"modulus-agent-task-{task.id}")
        with self._input_lock:
            task.thread = thread
        thread.start()
        return task.id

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
        arg = raw_arg.strip()
        parts = arg.split()

        if parts and parts[0].lower() == "ask":
            with self._input_lock:
                all_tasks = [self.tasks.tasks[k] for k in sorted(self.tasks.tasks)]
            kept = [t.id for t in all_tasks if t.inbox is not None and t.inbox.kept_questions()]
            for t in all_tasks:
                self.put_kept_questions(t, again=True)
            where = ", ".join(f"#{n}" for n in kept)
            self.console.print(Text(f"  Questions are waiting in task {where}: answer them there, once it's idle." if kept
                                    else "  No questions are waiting for you.", style="dim"))
            return

        if parts and parts[0].lower() in ("stop", "cancel"):
            if len(parts) < 2:
                self.console.print(Text("  Usage: /watchers stop <id|all>", style="dim"))
                return
            target_id = parts[1].strip()
            if target_id.lower() == "all":
                cancelled_watchers = 0
                stopped_tasks = 0
                with self._input_lock:
                    all_tasks = list(self.tasks.tasks.values())
                for t in all_tasks:
                    if t.inbox is not None:
                        # One at a time: the task is told that a watch on a session is over
                        cancelled_watchers += sum(t.inbox.cancel(m.id) for m in t.inbox.monitors()
                                                  if m.live and m.kind == "session")
                        cancelled_watchers += t.inbox.cancel_all()
                    if t.started_by_task is not None and t.status in ("running", "waiting"):
                        if self.tasks.stop(t.id):
                            stopped_tasks += 1
                self.console.print(
                    Text(
                        f"  Stopped {cancelled_watchers} watcher(s) and {stopped_tasks} agent-started task(s).",
                        style="dim",
                    )
                )
                return

            with self._input_lock:
                all_tasks = list(self.tasks.tasks.values())
            for t in all_tasks:
                if t.inbox is not None and t.inbox.cancel(target_id):
                    self.console.print(Text(f"  Cancelled watcher {target_id} on task #{t.id}.", style="dim"))
                    return

            tid_str = target_id.lstrip("#")
            if tid_str.isdigit():
                tid = int(tid_str)
                task = self.tasks.tasks.get(tid)
                if task is not None and task.started_by_task is not None:
                    if task.inbox is not None:
                        task.inbox.cancel_all()
                    self.tasks.stop(tid)
                    self.console.print(Text(f"  Stopped agent-started task #{tid}.", style="dim"))
                    return

            self.console.print(Text(f"  No watcher or agent-started task matched {target_id!r}.", style="dim"))
            return

        with self._input_lock:
            all_tasks = [self.tasks.tasks[k] for k in sorted(self.tasks.tasks)]

        any_found = False
        for t in all_tasks:
            watchers = t.inbox.list_watchers() if t.inbox is not None else []
            ended = [m for m in t.inbox.monitors() if not m.live] if t.inbox is not None else []
            paused = t.inbox.check_auto_limit() if t.inbox is not None else None
            is_agent = t.started_by_task is not None
            refusals = list(t.auto_refusals)
            questions = t.inbox.kept_questions() if t.inbox is not None else []
            if not watchers and not ended and not paused and not is_agent and not refusals and not questions:
                continue
            any_found = True
            header = Text.assemble((f"  Task #{t.id}", "bold " + ACCENT), (f"  {t.title}", "dim"))
            if is_agent:
                header.append(f"  [agent-started by #{t.started_by_task}, {t.status}]", style="magenta")
            if paused:
                waits = f", {len(t.held.items)} waiting" if t.held else ""
                header.append(f"  [paused: {paused}{waits}]", style="yellow")
            self.console.print(header)
            for w in watchers:
                tags: list[str] = []
                if w["remaining"] is not None:
                    tags.append(f"{duration(w['remaining'])} left")
                if w.get("every"):
                    tags.append(f"every {duration(w['every'])}")
                if w.get("restored"):
                    tags.append("restored")
                meta_str = f" ({', '.join(tags)})" if tags else ""
                self.console.print(
                    Text.assemble(
                        ("    ", ""),
                        (w["id"], "bold"),
                        (f"  {w['kind']}{meta_str}  ", "dim"),
                        (w["label"] or "(no label)", ""),
                    )
                )
            for m in ended:
                ago = duration(max(0.0, time.time() - m.ended["at"]))
                self.console.print(Text(f"    {m.id}  {m.name} ended {ago} ago: {m.ended['reason']}", style="dim"))
            for r in refusals[-5:]:
                self.console.print(Text(f"    {r}", style="yellow"))
            for q in questions:
                asked_for = f", for: {clip(q.request, 60)}" if q.request else ""
                self.console.print(Text.assemble(
                    ("    question  ", "yellow"), (question_summary(q.question), ""),
                    (f"  (asked {duration(max(0.0, time.time() - q.asked_at))} ago{asked_for}; /watchers ask)", "dim")))

        if not any_found:
            self.console.print(Text("  No active watchers, scheduled wake-ups, or agent-started tasks.", style="dim"))

    def _rebuild_task_transcript(self, task: Task, records: list[Any] | None = None) -> None:
        """Rebuild a task's transcript from its conversation memory and run records."""
        # Once per task. Not "when its transcript is empty": the focused task's transcript already holds the
        # banner when the session is restored, and its history was left out while the other tasks got theirs
        if task.history_restored:
            return
        task.history_restored = True
        exchanges: list[tuple[str, str]] = []
        deployment = self.deployment
        memories = getattr(deployment, "memories", None) or {}
        seen_turns: set[tuple[float, str, str]] = set()
        turns: list[tuple[float, str, str]] = []
        for agent_name, mems in memories.items():
            if not isinstance(mems, dict):
                continue
            for mem in mems.values():
                if not hasattr(mem, "history"):
                    continue
                for turn in mem.history(task.session_id, agent_name):
                    key = (
                        float(getattr(turn, "at", 0.0)),
                        str(getattr(turn, "user", "")),
                        str(getattr(turn, "reply", "")),
                    )
                    if key not in seen_turns:
                        seen_turns.add(key)
                        turns.append(key)
        if turns:
            turns.sort(key=lambda item: item[0])
            exchanges = [(user, reply) for _, user, reply in turns]
        elif records:
            ordered = sorted(records, key=lambda r: float(r.data.get("started") or r.data.get("created") or 0.0))
            for rec in ordered:
                user_text = str(rec.data.get("text") or "")
                reply_text = str(rec.data.get("output") or "") if rec.status == "done" else ""
                if user_text or reply_text:
                    exchanges.append((user_text, reply_text))
        if not exchanges:
            return
        task_console = _TaskConsole(self, task)
        for user_text, reply_text in exchanges:
            if user_text := persons_words(user_text):
                task_console.print(Text.assemble(("> ", "bold " + ACCENT), (user_text, "")))
            if reply_text:
                grid = Table.grid(padding=(0, 1))
                grid.add_column(width=1, no_wrap=True)
                grid.add_column()
                grid.add_row(Text("⏺", style=f"bold {ACCENT}"), Markdown(reply_text))
                task_console.print(grid)

    def _restore_tasks(self) -> None:
        """Restore all tasks for this session, rebuild transcripts, and resume unfinished runs."""
        from modulus.core.reports import circle
        from modulus.core.sessions import record_session, session_reports_to, session_tasks

        deployment = self.deployment
        dep_name = getattr(deployment, "name", "")
        ws = os.environ.get("MODULUS_CWD") or os.getcwd()
        if dep_name and self.reports_to:
            record_session(dep_name, ws, self.conversation, reports_to=self.reports_to)
        elif dep_name:
            self.reports_to = session_reports_to(dep_name, ws, self.conversation)
        if self.reports_to and (why := circle(self.session_id, self.reports_to)):
            # The sessions above it changed since the link was saved
            self.reports_to = None
            if dep_name:
                record_session(dep_name, ws, self.conversation, reports_to="")
            self.console.print(Text(f"  This session no longer reports to another one: {why}. Its questions and results "
                                    "stay here.", style="yellow"))
        self._announce_restart(again=True)
        legacy = getattr(self, "_in_legacy_loop", False) or os.environ.get("MODULUS_TUI_LEGACY") == "1"

        # 1. Restore saved tasks from the session entry (empty for older entries without a task list).
        saved_watchers: dict[int, list[dict[str, Any]]] = {}
        saved_auto_limits: dict[int, dict[str, Any]] = {}
        saved_held: dict[int, Any] = {}
        saved_questions: dict[int, list[str]] = {}
        saved_ids: set[int] = set()
        with self._input_lock:
            # With another session chosen, the wake-ups that waited in the last one are over; messages go along
            for task in self.tasks.tasks.values():
                for text in task.held.take()[1]:
                    put(task, text)
        if dep_name:
            for item in session_tasks(dep_name, ws, self.conversation):
                try:
                    tid = int(item["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                if legacy and tid != 1:
                    continue
                saved_ids.add(tid)
                title = str(item.get("title") or "")
                sid = str(item.get("session_id") or (self.conversation if tid == 1 else f"{self.conversation}-p{tid}"))
                raw_parent = item.get("started_by_task")
                started_by = int(raw_parent) if isinstance(raw_parent, int) else None
                started_prompt = str(item.get("started_prompt") or "")
                saved_requests = [
                    {"started": float(r["started"]), "text": str(r.get("text") or "")}
                    for r in item.get("requests") or []
                    if isinstance(r, dict) and isinstance(r.get("started"), (int, float))
                ]
                if isinstance(item.get("watchers"), list) and item["watchers"]:
                    saved_watchers[tid] = item["watchers"]
                if isinstance(item.get("questions"), list) and item["questions"]:
                    saved_questions[tid] = [str(q) for q in item["questions"]]
                if isinstance(item.get("auto_limits"), dict):
                    saved_auto_limits[tid] = item["auto_limits"]
                if isinstance(item.get("held"), list) and item["held"]:
                    saved_held[tid] = item["held"]
                left_behind = str(item.get("left_behind") or "")
                said = item.get("said")
                said = [s for s in said if isinstance(s, str)] if isinstance(said, list) else []
                with self._input_lock:
                    self.tasks.next_id = max(self.tasks.next_id, tid + 1)
                    existing = self.tasks.tasks.get(tid)
                    if existing is not None:
                        if title and not existing.title:
                            existing.title = title
                        existing.session_id = sid
                        if started_by is not None:
                            existing.started_by_task = started_by
                        if started_prompt:
                            existing.started_prompt = started_prompt
                        if saved_requests and not existing.requests:
                            existing.requests = saved_requests
                        existing.scope = from_dict(item.get("scope"))
                        existing.brief = addressing.saved_brief(self, item)
                        existing.said = said
                        existing.left_behind = existing.left_behind or left_behind
                    else:
                        self.tasks.tasks[tid] = Task(
                            id=tid,
                            title=title,
                            session_id=sid,
                            status="idle",
                            started_by_task=started_by,
                            started_prompt=started_prompt,
                            requests=saved_requests,
                            scope=from_dict(item.get("scope")),
                            brief=addressing.saved_brief(self, item),
                            said=said,
                            left_behind=left_behind,
                        )

        # 2. Scan run_store for records belonging to this session or its -pN tasks
        # (also handles pre-Step-8 sessions that had no saved task list).
        run_store = getattr(deployment, "run_store", None)
        records_by_sid: dict[str, list[Any]] = {}
        latest_by_sid: dict[str, Any] = {}
        prefix = f"{self.conversation}-p"
        # A task missing from a saved task list was dismissed: its finished runs don't bring it back, only an
        # unfinished one, which still needs resuming
        dismissed: set[int] = set()
        if run_store is not None:
            for record in run_store.list():
                sid = str(record.data.get("session_id") or "")
                if not sid:
                    continue
                records_by_sid.setdefault(sid, []).append(record)
                if sid not in latest_by_sid:
                    latest_by_sid[sid] = record
                if not legacy and sid.startswith(prefix):
                    suffix = sid[len(prefix):]
                    if suffix.isdigit():
                        pid = int(suffix)
                        with self._input_lock:
                            self.tasks.next_id = max(self.tasks.next_id, pid + 1)
                            if (saved_ids and pid not in saved_ids and pid not in self.tasks.tasks
                                    and latest_by_sid[sid] is record and record.status not in RESUMED_STATUSES):
                                dismissed.add(pid)
                            if pid not in self.tasks.tasks and pid not in dismissed:
                                desc = record.describe()
                                prompt_text = desc.get("text") or ""
                                self.tasks.tasks[pid] = Task(
                                    id=pid,
                                    title=_clip_title(prompt_text),
                                    session_id=sid,
                                    status="idle",
                                )

        # 3. For every task, rebuild its transcript and resume any unfinished run.
        with self._input_lock:
            all_tasks = sorted(self.tasks.tasks.values(), key=lambda t: t.id)
        if not legacy:
            self.sent.restore(latest_by_sid, RESUMED_STATUSES)

        resumed = 0
        for task in all_tasks:
            if legacy and task.id != 1:
                continue
            task_records = records_by_sid.get(task.session_id, [])
            self._rebuild_task_transcript(task, task_records)
            record = latest_by_sid.get(task.session_id)
            if record is None:
                continue
            status = record.status
            if status == "done":
                out = str(record.data.get("output") or "")
                started = record.data.get("started")
                finished = record.data.get("finished") or record.data.get("updated")
                rec_elapsed: float | None = None
                if (
                    isinstance(started, (int, float))
                    and isinstance(finished, (int, float))
                    and finished > started
                ):
                    rec_elapsed = float(finished) - float(started)
                with self._input_lock:
                    if task.status == "idle":
                        task.status = "done"
                        task.elapsed = rec_elapsed
                        task.doing = "done"
                        task.result = out
                    # What the task spent before the restart, for the task list
                    earlier = sum(float(r.data.get("cost") or 0.0) for r in task_records)
                    task.spent["cost"] = max(float(task.spent.get("cost") or 0.0), earlier)
                continue
            if status not in RESUMED_STATUSES:
                continue
            with self._input_lock:
                if task.status in ("running", "waiting") or task.thread is not None:
                    continue
            if gave_up(record):
                self.console.print(Text(
                    f"  Task #{task.id} isn't resumed: the session ended {MAX_TRIES} times while it ran. To go on with it, "
                    "send it a message", style="yellow"))
                continue
            event = deployment.new_event(record.data.get("node") or self.node)
            if not self._limit(event):
                continue
            if status == "interrupted":
                record.set(restarts=int(record.data.get("restarts") or 0) + 1)
            desc = record.describe()
            prompt_text = desc.get("text") or task.title
            task_console = _TaskConsole(self, task)
            p_activity = Activity(task_console, show_thinking=self.show_thinking)
            with self._input_lock:
                if not task.title and prompt_text:
                    task.title = _clip_title(prompt_text)
                task.status = "running"
                task.event = event
                task.started = time.monotonic()
                task.doing = "resuming"
                task.activity = p_activity
                self.sent.resumes(task, record.id)
                self._request_began(task, prompt_text)
                task.spent["cost"] = max(float(task.spent.get("cost") or 0.0), float(record.data.get("cost") or 0.0))

            ask = self._make_task_asker(task)
            drain = lambda t=task: self._drain_task_interjections(t)  # noqa: E731
            task.steer_now.clear()
            ctx = contextvars.copy_context()

            def _make_worker(
                rec_id: str,
                p_task: Task,
                p_event: Any,
                p_act: Activity,
                p_ask: Any,
                p_drain: Any,
                p_ctx: Any,
            ):
                def _run() -> None:
                    from modulus.core.resources.inbox import with_inbox, with_spawner

                    p_inbox = self._ensure_task_inbox(p_task) if self._on_inbox_deliver is not None else None
                    p_spawner = self._make_task_spawner(p_task) if self._on_inbox_deliver is not None else None

                    def _invoke() -> None:
                        with (asking(p_ask), steering(p_drain, p_task.steer_now), answering_workers(self, p_task), with_inbox(p_inbox),
                              with_spawner(p_spawner), self._session_context(p_task.id),
                              with_scope(p_task.scope, p_task.said), self._briefed(p_task, p_event, resumed=True)):
                            deployment.resume(rec_id, self._noting_merge(p_task, p_act.on_event), p_event)

                    try:
                        p_ctx.run(_invoke)
                    except Exception as e:
                        p_event.error = {"message": str(e)}
                    with self._input_lock:
                        p_task.activity = None
                        p_task.event = None
                    self._settle(p_task, p_event)
                    self.sent.ended(p_task)
                    self._count(p_act, task=p_task)
                    self._push_done(p_task, self._publish_task_done(p_task, cost=p_act.cost, by_agent=p_act.cost_by_agent,
                                                                    questions=p_act.questions))
                    if self.reporting is not None:
                        self.reporting.turn_ended(p_task, ok=p_task.status not in ("error", "idle", "stopped"),
                                                  failed=p_task.status == "error")
                return _run

            t = threading.Thread(
                target=_make_worker(record.id, task, event, p_activity, ask, drain, ctx),
                name=f"modulus-task-{task.id}",
                daemon=True,
            )
            with self._input_lock:
                task.thread = t
            t.start()
            resumed += 1
            self.console.print(Text(f"  ⏺ [task #{task.id}] resumed: {clip(prompt_text, 100)}", style="cyan"))
        if resumed:
            self.console.print(Text("  Use /task to switch tasks, or keep chatting normally.", style="dim"))

        # What automatic turns asked and the person never saw. Only its text is saved, not what a yes would allow
        for task in all_tasks:
            for question in saved_questions.get(task.id, []):
                _TaskConsole(self, task).print(Text(
                    f"  Asked while you were away, and not answered before modulus closed: {question_summary(question)}"
                    "\n  Tell the agent if it should still go ahead: it asks again.", style="yellow"))

        # 4. Restore saved automatic-work limits and pending watchers for each task.
        if not legacy and (saved_watchers or saved_auto_limits or saved_held):
            now_wall = time.time()
            for task in all_tasks:
                limits = saved_auto_limits.get(task.id)
                watchers = saved_watchers.get(task.id) or []
                held = saved_held.get(task.id)
                if not limits and not watchers and not held:
                    continue
                inbox = self._ensure_task_inbox(task)
                if limits:
                    inbox.restore_auto_limits(limits, now_wall=now_wall)
                with self._input_lock:
                    task.held.load(held)
                seen_lost_pids: set[str] = set()
                for w in watchers:
                    if not isinstance(w, dict):
                        continue
                    kind = w.get("kind")
                    if kind == "wakeup":
                        note = str(w.get("note") or "").strip()
                        due_at = w.get("due_at")
                        every = float(w.get("every") or 0.0)
                        if not note or not isinstance(due_at, (int, float)):
                            continue
                        remaining = float(due_at) - now_wall
                        if remaining > 0:
                            inbox.schedule_wakeup(
                                remaining,
                                note,
                                every=every,
                                restored=True,
                                due_at=float(due_at),
                            )
                        else:
                            overdue_secs = max(0.0, -remaining)
                            if overdue_secs >= 60:
                                overdue_str = f"{int(round(overdue_secs / 60))}m"
                            else:
                                overdue_str = f"{max(1, int(round(overdue_secs)))}s"
                            inbox.deliver(
                                f"[automatic] wake-up: {note} (overdue by {overdue_str}, modulus was closed)"
                            )
                            if every > 0:
                                inbox.schedule_wakeup(every, note, every=every, restored=True)
                    elif kind == "session":
                        inbox.deliver(f"[automatic] your watch on session {str(w.get('session') or '')[:8]} ended when "
                                      "modulus restarted: it no longer wakes you, so start it again if you still need it")
                    elif kind in ("notify", "notify_on"):
                        pid = str(w.get("pid") or "").strip()
                        command = str(w.get("command") or "").strip()
                        if pid and pid in seen_lost_pids:
                            continue
                        if pid:
                            seen_lost_pids.add(pid)
                        pid_label = pid or "process"
                        log = str(w.get("log") or "").strip()
                        seen = (f"; what it printed until then is in {log}"
                                if log and os.path.exists(log) else "")
                        inbox.deliver(
                            f"[automatic] background {pid_label} ({command}) was running when modulus quit "
                            f"and is gone{seen}; restart it if it's still needed"
                        )
            self._save_session_tasks()
