# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextvars
import os
import signal
import sys
import threading
import time
from typing import Any

from rich.live import Live
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from modulus.core.resources.human import asking, steering
from modulus.core.resources.runtime.terminal.activity import Activity
from modulus.core.resources.runtime.terminal.formatting import (
    ACCENT,
    _handle_live_resize,
    clip,
    duration,
)
from modulus.core.resources.runtime.terminal.task import Task, _clip_title, _TaskConsole


class ParallelMixin:
    def _watch_parallel_view(self) -> None:
        """Show a live interactive view of the selected parallel task while idle until Esc."""
        with self._input_lock:
            pid = self._viewing_parallel
        if pid is None:
            return
        if not sys.stdin.isatty():
            self._print_parallel_detail(pid)
            with self._input_lock:
                self._viewing_parallel = None
            return

        def _snapshot():
            with self._input_lock:
                return (
                    self._draft,
                    list(self._queued),
                    self._selected_queued,
                    {
                        "cursor": self._cursor,
                        "slash_idx": self._slash_idx,
                        "slash_dismissed": self._slash_dismissed,
                        "history_pos": (self._history_idx + 1, len(self._history)) if self._history_idx is not None else None,
                        "btw": self._view.btw_snapshot(),
                        "parallel": self._parallel_snapshot(),
                        "selected_parallel": self._selected_parallel,
                        "viewing_parallel": self._viewing_parallel,
                    },
                )

        activity = Activity(self.console, show_thinking=self.show_thinking, input_box=_snapshot)
        import select
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_term = termios.tcgetattr(fd)
        import codecs
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        resized = [False]
        prev_winch = None
        if hasattr(signal, "SIGWINCH"):
            def _on_winch(_signum, _frame):
                resized[0] = True
            try:
                prev_winch = signal.signal(signal.SIGWINCH, _on_winch)
            except ValueError:
                prev_winch = None
        try:
            tty.setcbreak(fd)
            sys.stdout.write("\x1b[?2004h")
            sys.stdout.flush()
            with self._input_lock:
                self._in_watch = True
            with Live(activity, console=self.console, refresh_per_second=12, screen=True,
                      redirect_stdout=False, redirect_stderr=False) as live:
                last_size = (self.console.width, self.console.height)
                while True:
                    with self._input_lock:
                        if self._queued or self._immediate_commands:
                            self._viewing_parallel = None
                            break
                        if self._viewing_parallel is None:
                            break
                    cur_size = (self.console.width, self.console.height)
                    if resized[0] or cur_size != last_size:
                        resized[0] = False
                        last_size = cur_size
                        _handle_live_resize(live, self.console, screen=True)
                        live.refresh()
                    ready, _, _ = select.select([fd], [], [], 0.08)
                    if ready:
                        data = os.read(fd, 4096)
                        if not data:
                            with self._input_lock:
                                self._viewing_parallel = None
                            break
                        text = decoder.decode(data, final=False)
                        if "\x03" in text:
                            with self._input_lock:
                                self._viewing_parallel = None
                            break
                        if text:
                            self._feed_key(text)
                    live.update(activity)
        finally:
            if prev_winch is not None and hasattr(signal, "SIGWINCH"):
                try:
                    signal.signal(signal.SIGWINCH, prev_winch)
                except ValueError:
                    pass
            with self._input_lock:
                self._view.exit_watch()
            sys.stdout.write("\x1b[?2004l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, old_term)

    # ---------- messages and commands ----------

    def _parallel_ids(self) -> list[int]:
        """Return sorted task ids for background (/parallel) tasks (all tasks except task 1)."""
        return [tid for tid in sorted(self.tasks.tasks) if tid != 1]

    def _parallel_snapshot(self) -> list[dict[str, Any]]:
        """Return a thread-safe snapshot of background tasks for rendering."""
        return [row for row in self.tasks.snapshot() if row["id"] != 1]

    def _swap_parallel_view(self, delta: int) -> bool:
        """Switch the viewed parallel task to the next or previous one (caller holds _input_lock)."""
        pids = self._parallel_ids()
        if self._viewing_parallel not in pids or len(pids) < 2:
            return False
        self._viewing_parallel = pids[(pids.index(self._viewing_parallel) + delta) % len(pids)]
        if self._selected_parallel is not None:
            self._selected_parallel = self._viewing_parallel
        return True

    def _select_parallel(self, delta: int) -> bool:
        """Move selection through all tasks below the input (caller holds _input_lock)."""
        pids = sorted(self.tasks.tasks) if len(self.tasks.tasks) > 1 else []
        if not pids:
            self._selected_parallel = None
            return False
        if self._selected_parallel is None:
            if delta > 0:
                self._selected_parallel = pids[0]
                return True
            return False
        if self._selected_parallel not in pids:
            self._selected_parallel = pids[0]
            return True
        idx = pids.index(self._selected_parallel)
        nxt = idx + delta
        if nxt < 0:
            self._selected_parallel = None
            return True
        if nxt >= len(pids):
            self._selected_parallel = pids[-1]
            return True
        self._selected_parallel = pids[nxt]
        return True

    def _stop_selected_parallel(self) -> bool:
        """Cancel the currently selected running task (caller holds _input_lock)."""
        pid = self._selected_parallel
        if pid is None:
            return False
        return self.tasks.stop(pid)

    def _dismiss_selected_parallel(self) -> bool:
        """Remove a non-running task from the list (caller holds _input_lock)."""
        pid = self._selected_parallel
        if pid is None or pid not in self.tasks.tasks:
            return False
        pids = sorted(self.tasks.tasks)
        idx = pids.index(pid)
        if not self.tasks.dismiss(pid):
            return False
        self._save_session_tasks()
        if self._viewing_parallel == pid:
            self._viewing_parallel = None
        rem = sorted(self.tasks.tasks) if len(self.tasks.tasks) > 1 else []
        if not rem:
            self._selected_parallel = None
        else:
            self._selected_parallel = rem[min(idx, len(rem) - 1)]
        return True

    def _print_parallel_detail(self, pid: int) -> None:
        """Print a detailed view of one parallel task."""
        with self._input_lock:
            task = self.tasks.tasks.get(pid)
            if task is None or pid == 1:
                self.console.print(Text(f"  No parallel task #{pid}.", style="yellow"))
                return
            snap = next((t for t in self._parallel_snapshot() if t["id"] == pid), None)
        if snap is None:
            return
        status = snap["status"]
        style = "green" if status == "done" else ("yellow" if status == "stopped" else ("red" if status == "error" else "cyan"))
        self.console.print(Text.assemble(
            (f"  parallel #{pid} ", "bold"),
            (f"[{status} {duration(snap['elapsed'])}] ", style),
            (snap["prompt"], ""),
        ))
        task = self.tasks.tasks.get(pid)
        if task is not None:
            for item in list(task.transcript):
                self.console.print(item)
            if status == "running" and isinstance(task.activity, Activity):
                with task.activity.lock:
                    live_parts = task.activity._render_main_content()
                for item in live_parts:
                    self.console.print(item)

    def parallel_command(self, prompt: str) -> None:
        """Start a prompt in a background thread so multiple tasks can run in parallel, or manage runs."""
        prompt = prompt.strip()
        if not prompt:
            with self._input_lock:
                focused_id = self.tasks.focused
                now = time.monotonic()
                all_tasks = [
                    {
                        "id": t.id,
                        "title": t.title,
                        "status": t.status,
                        "elapsed": (
                            t.elapsed
                            if t.elapsed is not None
                            else ((now - t.started) if t.started else 0.0)
                        ),
                        "doing": t.doing,
                    }
                    for t in self.tasks.tasks.values()
                ]
            for t in all_tasks:
                status = t["status"]
                style = "green" if status == "done" else (
                    "red" if status in ("error", "stopped") else (
                        "yellow" if status == "waiting" else ("cyan" if status == "running" else "dim")
                    )
                )
                doing = f" · {t['doing']}" if status in ("running", "waiting") and t.get("doing") else ""
                marker = "▸ " if t["id"] == focused_id else "  "
                self.console.print(Text.assemble(
                    (f"{marker}#{t['id']} ", "bold"),
                    (f"[{status} {duration(t['elapsed'])}{doing}] ", style),
                    (clip(t["title"], 80), "dim"),
                ))
            return

        if prompt == "clear":
            with self._input_lock:
                finished = [
                    pid for pid in self._parallel_ids()
                    if self.tasks.tasks[pid].status not in ("running", "waiting")
                ]
                for pid in finished:
                    self.tasks.dismiss(pid)
                    if self._selected_parallel == pid:
                        self._selected_parallel = None
                    if self._viewing_parallel == pid:
                        self._viewing_parallel = None
            self.console.print(Text(f"  Cleared {len(finished)} finished parallel task{'s' if len(finished) != 1 else ''}.", style="dim"))
            return

        if prompt.startswith("#") and prompt[1:].isdigit():
            tid = int(prompt[1:])
            app = getattr(self, "_textual_app", None)
            ok = app.focus_task(tid) if app is not None else self.tasks.focus(tid)
            if not ok:
                self.console.print(Text(f"  No task #{tid}", style="yellow"))
            elif app is None:
                self._print_parallel_detail(tid)
            return

        parts = prompt.split(None, 1)
        if len(parts) == 2 and parts[0] == "view" and parts[1].lstrip("#").isdigit():
            tid = int(parts[1].lstrip("#"))
            app = getattr(self, "_textual_app", None)
            ok = app.focus_task(tid) if app is not None else self.tasks.focus(tid)
            if not ok:
                self.console.print(Text(f"  No task #{tid}", style="yellow"))
            elif app is None:
                self._print_parallel_detail(tid)
            return

        if len(parts) == 2 and parts[0] == "stop" and parts[1].lstrip("#").isdigit():
            pid = int(parts[1].lstrip("#"))
            with self._input_lock:
                task = self.tasks.tasks.get(pid)
                if task is None or pid == 1:
                    self.console.print(Text(f"  No parallel task #{pid}.", style="yellow"))
                    return
                if task.status not in ("running", "waiting"):
                    self.console.print(Text(f"  Parallel task #{pid} is already {task.status}.", style="dim"))
                    return
                self.tasks.stop(pid)
            self.console.print(Text(f"  ✕ [parallel #{pid}] stopped", style="red"))
            return

        expanded = self._pastes.expand(prompt)
        reload = getattr(self.source, "reload_if_changed", None)
        if reload is not None:
            reload()

        task = self.tasks.new(expanded)
        pid = task.id
        self._save_session_tasks()
        from modulus.core.resources.runtime.terminal.task import _TaskConsole

        _TaskConsole(self, task).print(Text.assemble(("> ", "bold " + ACCENT), (expanded, "")))
        ctx = contextvars.copy_context()

        def _worker() -> None:
            try:
                ctx.run(self.run_request, task, expanded)
                # Drain any follow-up messages queued on this task while it was running
                while True:
                    with self._input_lock:
                        if task.status == "stopped":
                            break
                        next_text = task.queued.popleft() if task.queued else None
                    if next_text is None:
                        break
                    if next_text.strip():
                        q_lines = next_text.splitlines() or [next_text]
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
                elapsed = time.monotonic() - (task.started or time.monotonic())
                with self._input_lock:
                    if task.status in ("running", "waiting", "idle"):
                        task.status = "error"
                        task.elapsed = elapsed
                        task.error = str(e)
                        task.doing = "error"
                if getattr(self.reports, "_last_state", None) in ("working", "blocked"):
                    self._update_task_reports()
                if self._textual_app is None:
                    self.console.print(
                        Text(f"\n✕ [parallel #{pid}] failed ({duration(elapsed)}): {clip(str(e), 120)}", style="red")
                    )
                return
            finally:
                if self._textual_app is not None:
                    try:
                        self._textual_app.post_message(self._textual_app._RefreshBottom())
                    except Exception:
                        pass
            if self._textual_app is not None:
                return
            elapsed = task.elapsed if task.elapsed is not None else 0.0
            if task.status == "error":
                msg = task.error or "failed"
                self.console.print(
                    Text(f"\n✕ [parallel #{pid}] failed ({duration(elapsed)}): {clip(msg, 120)}", style="red")
                )
            elif task.status == "done":
                reply = (task.result or "").strip()
                summary = clip(reply.splitlines()[0] if reply else "done", 120)
                self.console.print(
                    Text(f"\n⏺ [parallel #{pid}] done ({duration(elapsed)}): {summary}", style="green")
                )

        thread = threading.Thread(target=_worker, name=f"modulus-parallel-{pid}", daemon=True)
        with self._input_lock:
            task.thread = thread
        thread.start()
        self.console.print(Text(f"  ⏺ [parallel #{pid}] started: {clip(prompt, 100)}", style="cyan"))

    def _rebuild_task_transcript(self, task: Task, records: list[Any] | None = None) -> None:
        """Rebuild a task's transcript from its conversation memory and run records."""
        if task.transcript:
            return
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
                    key = (float(getattr(turn, "at", 0.0)), str(getattr(turn, "user", "")), str(getattr(turn, "reply", "")))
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
            if user_text:
                task_console.print(Text.assemble(("> ", "bold " + ACCENT), (user_text, "")))
            if reply_text:
                grid = Table.grid(padding=(0, 1))
                grid.add_column(width=1, no_wrap=True)
                grid.add_column()
                grid.add_row(Text("⏺", style=f"bold {ACCENT}"), Markdown(reply_text))
                task_console.print(grid)

    def _restore_parallel_runs(self) -> None:
        """Restore all tasks for this session, rebuild transcripts, and resume unfinished runs."""
        from modulus.core.sessions import session_tasks

        deployment = self.deployment
        dep_name = getattr(deployment, "name", "")
        ws = os.environ.get("MODULUS_CWD") or os.getcwd()

        # 1. Restore saved tasks from the session entry (empty for older entries without a task list).
        if dep_name:
            for item in session_tasks(dep_name, ws, self.session_id):
                try:
                    tid = int(item["id"])
                except (KeyError, TypeError, ValueError):
                    continue
                title = str(item.get("title") or "")
                sid = str(item.get("session_id") or (self.session_id if tid == 1 else f"{self.session_id}-p{tid}"))
                with self._input_lock:
                    self.tasks.next_id = max(self.tasks.next_id, tid + 1)
                    existing = self.tasks.tasks.get(tid)
                    if existing is not None:
                        if title and not existing.title:
                            existing.title = title
                        existing.session_id = sid
                    else:
                        self.tasks.tasks[tid] = Task(
                            id=tid,
                            title=title,
                            session_id=sid,
                            status="idle",
                        )

        # 2. Scan run_store for records belonging to this session or its -pN tasks
        # (also handles pre-Step-8 sessions that had no saved task list).
        run_store = getattr(deployment, "run_store", None)
        records_by_sid: dict[str, list[Any]] = {}
        latest_by_sid: dict[str, Any] = {}
        prefix = f"{self.session_id}-p"
        if run_store is not None:
            for record in run_store.list():
                sid = str(record.data.get("session_id") or "")
                if not sid:
                    continue
                records_by_sid.setdefault(sid, []).append(record)
                if sid not in latest_by_sid:
                    latest_by_sid[sid] = record
                if sid.startswith(prefix):
                    suffix = sid[len(prefix):]
                    if suffix.isdigit():
                        pid = int(suffix)
                        with self._input_lock:
                            self.tasks.next_id = max(self.tasks.next_id, pid + 1)
                            if pid not in self.tasks.tasks:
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

        resumed = 0
        for task in all_tasks:
            task_records = records_by_sid.get(task.session_id, [])
            self._rebuild_task_transcript(task, task_records)
            record = latest_by_sid.get(task.session_id)
            if record is None:
                continue
            status = record.status
            if status == "done":
                out = str(record.data.get("output") or "")
                with self._input_lock:
                    if task.status == "idle":
                        task.status = "done"
                        task.elapsed = 0.0
                        task.doing = "done"
                        task.result = out
                    task.spent["cost"] = max(float(task.spent.get("cost") or 0.0), float(record.data.get("cost") or 0.0))
                continue
            if status not in ("interrupted", "paused", "failed"):
                continue
            with self._input_lock:
                if task.status in ("running", "waiting") or task.thread is not None:
                    continue
            event = deployment.new_event(record.data.get("node") or self.node)
            if not self._limit(event):
                continue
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
                    def _invoke() -> None:
                        with asking(p_ask), steering(p_drain, p_task.steer_now):
                            deployment.resume(rec_id, p_act.on_event, p_event)

                    try:
                        p_ctx.run(_invoke)
                    except Exception as e:
                        elapsed = time.monotonic() - p_task.started
                        with self._input_lock:
                            p_task.activity = None
                            p_task.event = None
                            if p_task.status in ("running", "waiting"):
                                p_task.status = "stopped" if p_event.cancel.is_set() else "error"
                                p_task.elapsed = elapsed
                                p_task.error = "stopped" if p_event.cancel.is_set() else str(e)
                                p_task.doing = p_task.status
                        return
                    elapsed = time.monotonic() - p_task.started
                    with self._input_lock:
                        p_task.activity = None
                        p_task.event = None
                        if p_task.status in ("running", "waiting"):
                            p_task.status = "stopped" if p_event.cancel.is_set() else "done"
                            p_task.elapsed = elapsed
                            p_task.result = str(p_event.response or "")
                            p_task.doing = p_task.status
                    self._count(p_act, task=p_task)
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
            self.console.print(Text(f"  ⏺ [parallel #{task.id}] resumed: {clip(prompt_text, 100)}", style="cyan"))
        if resumed:
            self.console.print(Text("  Type /parallel to check status, or keep chatting normally.", style="dim"))
