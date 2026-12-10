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
from rich.text import Text

from modulus.core.resources.human import asking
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

    def _restore_parallel_runs(self) -> None:
        """Restore completed parallel tasks and resume unfinished ones belonging to this session."""
        deployment = self.deployment
        run_store = getattr(deployment, "run_store", None)
        if run_store is None:
            return
        prefix = f"{self.session_id}-p"
        by_pid: dict[int, Any] = {}
        for record in run_store.list():
            sid = str(record.data.get("session_id") or "")
            if not sid.startswith(prefix):
                continue
            suffix = sid[len(prefix):]
            if not suffix.isdigit():
                continue
            pid = int(suffix)
            if pid not in by_pid:
                by_pid[pid] = record
        if not by_pid:
            return
        resumed = 0
        for pid in sorted(by_pid):
            record = by_pid[pid]
            with self._input_lock:
                self.tasks.next_id = max(self.tasks.next_id, pid + 1)
                if pid in self.tasks.tasks:
                    continue
            desc = record.describe()
            prompt_text = desc.get("text") or ""
            status = record.status
            if status == "done":
                out = str(record.data.get("output") or "")
                task = Task(
                    id=pid,
                    title=_clip_title(prompt_text),
                    session_id=f"{self.session_id}-p{pid}",
                    status="done",
                    started=time.monotonic(),
                    elapsed=0.0,
                    doing="done",
                    result=out,
                )
                task.spent["cost"] = float(record.data.get("cost") or 0.0)
                with self._input_lock:
                    self.tasks.tasks[pid] = task
                continue
            if status not in ("interrupted", "paused", "failed"):
                continue
            event = deployment.new_event(record.data.get("node") or self.node)
            if not self._limit(event):
                continue
            task = Task(
                id=pid,
                title=_clip_title(prompt_text),
                session_id=f"{self.session_id}-p{pid}",
                status="running",
                event=event,
                started=time.monotonic(),
                doing="resuming",
            )
            task.spent["cost"] = float(record.data.get("cost") or 0.0)
            task_console = _TaskConsole(self, task)
            p_activity = Activity(task_console, show_thinking=self.show_thinking)
            task.activity = p_activity
            with self._input_lock:
                self.tasks.tasks[pid] = task

            ask = self._make_task_asker(task)
            ctx = contextvars.copy_context()

            def _make_worker(rec_id: str, p_task: Task, p_event: Any, p_act: Activity, p_ask: Any, p_ctx: Any):
                def _run() -> None:
                    try:
                        with asking(p_ask):
                            p_ctx.run(deployment.resume, rec_id, p_act.on_event, p_event)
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
                target=_make_worker(record.id, task, event, p_activity, ask, ctx),
                name=f"modulus-parallel-{pid}",
                daemon=True,
            )
            with self._input_lock:
                task.thread = t
            t.start()
            resumed += 1
            self.console.print(Text(f"  ⏺ [parallel #{pid}] resumed: {clip(prompt_text, 100)}", style="cyan"))
        if resumed:
            self.console.print(Text("  Type /parallel to check status, or keep chatting normally.", style="dim"))
