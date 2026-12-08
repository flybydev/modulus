# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import os
import queue
import secrets
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

from rich.live import Live
from rich.markdown import Markdown
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from modulus.core.resources.human import asking
from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.terminal.activity import Activity
from modulus.core.resources.runtime.terminal.formatting import (
    ACCENT,
    DONE,
    _handle_live_resize,
    clip,
    duration,
)
from modulus.core.resources.runtime.terminal.state import _flush_partial, _full_history, _parallel_outcome_parts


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
                        "btw": dict(self._btw_panel) if self._btw_panel else None,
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
        import signal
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
                self._in_watch = False
            sys.stdout.write("\x1b[?2004l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, old_term)

    # ---------- messages and commands ----------

    def _parallel_snapshot(self) -> List[Dict[str, Any]]:
        """Return a thread-safe snapshot of parallel tasks for rendering (caller holds _input_lock)."""
        now = time.monotonic()
        out: List[Dict[str, Any]] = []
        for pid, info in self._parallel_runs.items():
            elapsed = info.get("elapsed")
            if elapsed is None:
                elapsed = max(0.0, now - info["started"])
            out.append({
                "id": pid,
                "prompt": info["prompt"],
                "status": info["status"],
                "elapsed": elapsed,
                "doing": info.get("doing", ""),
                "live_text": info.get("live_text", ""),
                "events": list(info.get("events") or []),
                "history": _full_history(info),
                "result": info.get("result"),
                "error": info.get("error"),
                "input_tokens": info.get("input_tokens", 0),
                "output_tokens": info.get("output_tokens", 0),
                "cost": info.get("cost", 0.0),
                "activity": info.get("activity"),
            })
        return out

    def _swap_parallel_view(self, delta: int) -> bool:
        """Switch the viewed parallel task to the next or previous one (caller holds _input_lock)."""
        pids = list(self._parallel_runs.keys())
        if self._viewing_parallel not in pids or len(pids) < 2:
            return False
        self._viewing_parallel = pids[(pids.index(self._viewing_parallel) + delta) % len(pids)]
        if self._selected_parallel is not None:
            self._selected_parallel = self._viewing_parallel
        return True

    def _select_parallel(self, delta: int) -> bool:
        """Move selection through parallel tasks below the input (caller holds _input_lock)."""
        pids = list(self._parallel_runs.keys())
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
        """Cancel the currently selected running parallel task (caller holds _input_lock)."""
        pid = self._selected_parallel
        if pid is None or pid not in self._parallel_runs:
            return False
        info = self._parallel_runs[pid]
        if info["status"] != "running":
            return False
        cancel = info.get("cancel")
        if cancel is not None:
            cancel.set()
        info["status"] = "stopped"
        info["elapsed"] = time.monotonic() - info["started"]
        info["doing"] = "stopped"
        return True

    def _dismiss_selected_parallel(self) -> bool:
        """Remove a finished parallel task from the list (caller holds _input_lock)."""
        pid = self._selected_parallel
        if pid is None or pid not in self._parallel_runs:
            return False
        info = self._parallel_runs[pid]
        if info["status"] == "running":
            return False
        pids = list(self._parallel_runs.keys())
        idx = pids.index(pid)
        del self._parallel_runs[pid]
        if self._viewing_parallel == pid:
            self._viewing_parallel = None
        rem = list(self._parallel_runs.keys())
        if not rem:
            self._selected_parallel = None
        else:
            self._selected_parallel = rem[min(idx, len(rem) - 1)]
        return True

    def _print_parallel_detail(self, pid: int) -> None:
        """Print a detailed view of one parallel task."""
        with self._input_lock:
            info = self._parallel_runs.get(pid)
            if info is None:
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
        p_activity = snap.get("activity")
        if isinstance(p_activity, Activity):
            with p_activity.lock:
                printed = list(p_activity.printed)
                live_parts = p_activity._render_main_content() if status == "running" else []
            for item in printed:
                self.console.print(item)
            if status == "running":
                for item in live_parts:
                    self.console.print(item)
            else:
                for item in _parallel_outcome_parts(snap, p_activity):
                    self.console.print(item)
            return
        for ev_line in snap["events"][-10:]:
            self.console.print(Text(f"    {ev_line}", style="dim"))
        if status != "running":
            for item in _parallel_outcome_parts(snap, None):
                self.console.print(item)
        elif snap["live_text"].strip():
            for ln in snap["live_text"].strip().splitlines()[-6:]:
                self.console.print(Text(f"    {ln}", style="dim"))

    def parallel_command(self, prompt: str) -> None:
        """Start a prompt in a background thread so multiple tasks can run in parallel, or manage runs."""
        prompt = prompt.strip()
        if not prompt:
            with self._input_lock:
                tasks = self._parallel_snapshot()
            if not tasks:
                self.console.print(Text("  No parallel runs yet. Use /parallel <prompt> to start one.", style="dim"))
                return
            for t in tasks:
                status = t["status"]
                style = "green" if status == "done" else ("red" if status in ("error", "stopped") else "cyan")
                doing = f" · {t['doing']}" if status == "running" and t.get("doing") else ""
                self.console.print(Text.assemble(
                    (f"  #{t['id']} ", "bold"),
                    (f"[{status} {duration(t['elapsed'])}{doing}] ", style),
                    (clip(t["prompt"], 80), "dim"),
                ))
            return

        if prompt == "clear":
            with self._input_lock:
                finished = [pid for pid, info in self._parallel_runs.items() if info["status"] != "running"]
                for pid in finished:
                    del self._parallel_runs[pid]
                    if self._selected_parallel == pid:
                        self._selected_parallel = None
                    if self._viewing_parallel == pid:
                        self._viewing_parallel = None
            self.console.print(Text(f"  Cleared {len(finished)} finished parallel task{'s' if len(finished) != 1 else ''}.", style="dim"))
            return

        if prompt.startswith("#") and prompt[1:].isdigit():
            self._print_parallel_detail(int(prompt[1:]))
            return

        parts = prompt.split(None, 1)
        if len(parts) == 2 and parts[0] == "view" and parts[1].lstrip("#").isdigit():
            self._print_parallel_detail(int(parts[1].lstrip("#")))
            return

        if len(parts) == 2 and parts[0] == "stop" and parts[1].lstrip("#").isdigit():
            pid = int(parts[1].lstrip("#"))
            with self._input_lock:
                info = self._parallel_runs.get(pid)
                if info is None:
                    self.console.print(Text(f"  No parallel task #{pid}.", style="yellow"))
                    return
                if info["status"] != "running":
                    self.console.print(Text(f"  Parallel task #{pid} is already {info['status']}.", style="dim"))
                    return
                cancel = info.get("cancel")
                if cancel is not None:
                    cancel.set()
                info["status"] = "stopped"
                info["elapsed"] = time.monotonic() - info["started"]
                info["doing"] = "stopped"
            self.console.print(Text(f"  ✕ [parallel #{pid}] stopped", style="red"))
            return

        expanded = self._pastes.expand(prompt)
        reload = getattr(self.source, "reload_if_changed", None)
        if reload is not None:
            reload()
        deployment = self.deployment
        if hasattr(deployment, "new_event"):
            event = deployment.new_event(self.node)
        else:
            from modulus.core.resources.deployment import Event
            event = Event(origin=self.node, cancel=threading.Event())
        if not self._limit(event):
            return

        p_activity = Activity(self.console, show_thinking=self.show_thinking, capture=True)
        with self._input_lock:
            self._parallel_seq += 1
            pid = self._parallel_seq
            info: Dict[str, Any] = {
                "prompt": expanded,
                "status": "running",
                "started": time.monotonic(),
                "elapsed": None,
                "result": None,
                "error": None,
                "thread": None,
                "cancel": event.cancel,
                "doing": "starting",
                "live_text": "",
                "events": [],
                "history": [],
                "partial": "",
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": 0.0,
                "activity": p_activity,
            }
            self._parallel_runs[pid] = info

        run_session = f"{self.session_id}-p{pid}"

        def _on_parallel_event(e: Dict[str, Any]) -> None:
            self._handle_parallel_event(info, e)

        def _worker():
            try:
                with asking(None):
                    deployment.push(self.node, expanded, run_session, _on_parallel_event, event)
            except Exception as e:
                elapsed = time.monotonic() - info["started"]
                with self._input_lock:
                    if info["status"] == "running":
                        info["status"] = "stopped" if event.cancel.is_set() else "error"
                        info["elapsed"] = elapsed
                        info["error"] = "stopped" if event.cancel.is_set() else str(e)
                        info["doing"] = info["status"]
                if not event.cancel.is_set():
                    self.console.print(Text(f"\n✕ [parallel #{pid}] failed ({duration(elapsed)}): {clip(str(e), 120)}", style="red"))
                return
            elapsed = time.monotonic() - info["started"]
            if event.cancel.is_set():
                with self._input_lock:
                    info["status"] = "stopped"
                    info["elapsed"] = elapsed
                    info["error"] = "stopped"
                    info["doing"] = "stopped"
                return
            if event.error:
                msg = event.error.get("message", "failed")
                with self._input_lock:
                    info["status"] = "error"
                    info["elapsed"] = elapsed
                    info["error"] = msg
                    info["doing"] = "error"
                self.console.print(Text(f"\n✕ [parallel #{pid}] failed ({duration(elapsed)}): {clip(msg, 120)}", style="red"))
            else:
                reply = (event.response or "").strip()
                with self._input_lock:
                    info["status"] = "done"
                    info["elapsed"] = elapsed
                    info["result"] = reply
                    info["doing"] = "done"
                summary = clip(reply.splitlines()[0] if reply else "done", 120)
                self.console.print(Text(f"\n⏺ [parallel #{pid}] done ({duration(elapsed)}): {summary}", style="green"))

        thread = threading.Thread(target=_worker, name=f"modulus-parallel-{pid}", daemon=True)
        with self._input_lock:
            info["thread"] = thread
        thread.start()
        self.console.print(Text(f"  ⏺ [parallel #{pid}] started: {clip(prompt, 100)}", style="cyan"))

    def _handle_parallel_event(self, info: Dict[str, Any], e: Dict[str, Any]) -> None:
        """Forward a parallel task's event to its Activity and update summary fields."""
        with self._input_lock:
            if info["status"] != "running":
                return
            p_activity = info.get("activity")
        if isinstance(p_activity, Activity):
            p_activity.on_event(e)
        ev = e.get("event") or ""
        with self._input_lock:
            if info["status"] != "running":
                return
            if ev in ("tool", "step", "turn_done"):
                _flush_partial(info)
            if ev == "delta":
                if e.get("kind") == "thinking":
                    info["doing"] = "thinking"
                    if not info["live_text"]:
                        info["live_text"] = (info["live_text"] + (e.get("text") or ""))[-2000:]
                else:
                    info["doing"] = "writing"
                    info["live_text"] = (info["live_text"] + (e.get("text") or ""))[-2000:]
                    info["partial"] += e.get("text") or ""
            elif ev == "tool":
                name = e.get("name") or "tool"
                info["doing"] = f"running {name}"
                info["history"].append(f"> tool {name}")
                info["events"].append(f"tool {name}")
                if len(info["events"]) > 30:
                    info["events"] = info["events"][-30:]
            elif ev == "tool_done":
                info["doing"] = "thinking"
            elif ev == "turn":
                info["doing"] = "thinking"
            elif ev == "step":
                step = e.get("step") or e.get("agent") or "step"
                info["doing"] = f"step {step}"
                info["history"].append(f"> step {step}")
                info["events"].append(f"step {step}")
                if len(info["events"]) > 30:
                    info["events"] = info["events"][-30:]
            elif ev == "turn_done":
                info["input_tokens"] += int(e.get("input_tokens") or 0)
                info["output_tokens"] += int(e.get("output_tokens") or 0)
                info["cost"] += float(e.get("cost") or 0.0)

    def _restore_parallel_runs(self) -> None:
        """Restore completed parallel tasks and resume unfinished ones belonging to this session."""
        deployment = self.deployment
        run_store = getattr(deployment, "run_store", None)
        if run_store is None:
            return
        prefix = f"{self.session_id}-p"
        by_pid: Dict[int, Any] = {}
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
                self._parallel_seq = max(self._parallel_seq, pid)
                if pid in self._parallel_runs:
                    continue
            desc = record.describe()
            prompt_text = desc.get("text") or ""
            status = record.status
            if status == "done":
                out = str(record.data.get("output") or "")
                with self._input_lock:
                    self._parallel_runs[pid] = {
                        "id": pid,
                        "prompt": prompt_text,
                        "status": "done",
                        "started": time.monotonic(),
                        "elapsed": 0.0,
                        "result": out,
                        "error": None,
                        "thread": None,
                        "cancel": threading.Event(),
                        "doing": "done",
                        "live_text": out[-2000:],
                        "events": [],
                        "history": out.splitlines(),
                        "partial": "",
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost": float(record.data.get("cost") or 0.0),
                    }
                continue
            if status not in ("interrupted", "paused", "failed"):
                continue
            event = deployment.new_event(record.data.get("node") or self.node)
            if not self._limit(event):
                continue
            p_activity = Activity(self.console, show_thinking=self.show_thinking, capture=True)
            info: Dict[str, Any] = {
                "id": pid,
                "prompt": prompt_text,
                "status": "running",
                "started": time.monotonic(),
                "elapsed": None,
                "result": None,
                "error": None,
                "thread": None,
                "cancel": event.cancel,
                "doing": "resuming",
                "live_text": "",
                "events": [],
                "history": [],
                "partial": "",
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": float(record.data.get("cost") or 0.0),
                "activity": p_activity,
            }
            with self._input_lock:
                self._parallel_runs[pid] = info

            def _make_worker(rec_id: str, p_id: int, p_info: Dict[str, Any], p_event: Any):
                def _on_ev(e: Dict[str, Any]) -> None:
                    self._handle_parallel_event(p_info, e)

                def _run() -> None:
                    try:
                        with asking(None):
                            deployment.resume(rec_id, _on_ev, p_event)
                    except Exception as e:
                        elapsed = time.monotonic() - p_info["started"]
                        with self._input_lock:
                            if p_info["status"] == "running":
                                p_info["status"] = "stopped" if p_event.cancel.is_set() else "error"
                                p_info["elapsed"] = elapsed
                                p_info["error"] = "stopped" if p_event.cancel.is_set() else str(e)
                                p_info["doing"] = p_info["status"]
                        return
                    elapsed = time.monotonic() - p_info["started"]
                    with self._input_lock:
                        _flush_partial(p_info)
                        if p_info["status"] == "running":
                            p_info["status"] = "stopped" if p_event.cancel.is_set() else "done"
                            p_info["elapsed"] = elapsed
                            p_info["result"] = str(p_event.response or "")
                            p_info["doing"] = p_info["status"]
                return _run

            t = threading.Thread(target=_make_worker(record.id, pid, info, event), name=f"modulus-parallel-{pid}", daemon=True)
            with self._input_lock:
                info["thread"] = t
            t.start()
            resumed += 1
            self.console.print(Text(f"  ⏺ [parallel #{pid}] resumed: {clip(prompt_text, 100)}", style="cyan"))
        if resumed:
            self.console.print(Text("  Type /parallel to check status, or keep chatting normally.", style="dim"))
