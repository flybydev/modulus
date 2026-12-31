# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What others see of a chat over the session bus: its entry in the list of live sessions (`_session_bus_tasks`), what an
attached viewer starts from (`attach_snapshot`), and the changes it's sent after that (`publish_attach` and the others).
"""

from __future__ import annotations

import io
import time
from typing import Any

from rich.console import Console

from modulus.core.crash import scrub_value
from modulus.core.git import merge_queue
from modulus.terminal.host import ChatHost
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.listening import name as listening_name
from modulus.terminal.screen.views import AgentLine, is_quiet, trim, unwrap
from modulus.terminal.sessions import jobs
from modulus.terminal.tasks.task import Task


class ViewersMixin(ChatHost):
    """Mixin for TerminalChat: what attached viewers and other sessions are told."""

    def _session_bus_tasks(self) -> list[dict[str, Any]]:
        with self._input_lock:
            tasks = sorted(self.tasks.tasks.values(), key=lambda t: t.id)
        out = []
        for t in tasks:
            entry: dict[str, Any] = {"id": t.id, "title": t.title, "state": jobs.task_state(self, t),
                                     **self.background(t).counts(), **self._shown_job(t)}
            address = self.claude_address(t)
            if address:
                entry["claude_address"] = address
            if files := self._files_of(t, entry["state"]):
                entry["files"] = files
            out.append(entry)
        return out

    def _files_of(self, task: Task, state: str) -> list[str]:
        """
        The files that are this worker's own now: those of the task's brief and of the ones that wait, while it's at work,
        has messages queued or a merge under way. An idle one's are free.
        """
        with self._input_lock:
            waiting = [text for text in (*task.queued, task.taken) if text is not None]
            if state == "idle" and not waiting and not merge_queue.going():
                return []
            briefs = [task.brief.brief if task.brief is not None else None, *(getattr(text, "brief", None) for text in waiting)]
        return list(dict.fromkeys(name for one in briefs if one is not None for name in one.files))

    def _shown_job(self, task: Task) -> dict[str, Any]:
        """How the job a task coordinates stands, for who reads the session from outside; nothing without an open one."""
        shown = self.reporting.jobs.shown.get(task.id) if self.reporting is not None else None
        return {"job": shown} if shown else {}

    def _attach_bus(self) -> Any:
        app = getattr(self, "_textual_app", None)
        return getattr(app, "_session_bus", None) if app is not None else None

    def _attach_tasks(self) -> list[dict[str, Any]]:
        with self._input_lock:
            return [{"id": t.id, "title": t.title, "status": t.status, "doing": t.doing, **self.background(t).data(),
                     **self._shown_job(t),
                     **({"listening": who} if (who := listening_name(self, t.id)) else {})}
                    for t in sorted(self.tasks.tasks.values(), key=lambda t: t.id)]

    @staticmethod
    def render_ansi(renderable: Any, width: int) -> str:
        """A transcript item as ANSI text, for attached viewers."""
        buf = io.StringIO()
        Console(file=buf, force_terminal=True, color_system="truecolor", width=max(width, 20)).print(renderable)
        return buf.getvalue().rstrip("\n")

    # How many viewers were attached, and the agents bars they were sent (publish_agents)
    _sent_agents: tuple[int, dict[int, list[dict[str, Any]]]] = (0, {})

    def attach_snapshot(self) -> dict[str, Any]:
        """What an attaching client starts from: the task list and the focused task's recent transcript."""
        width = self.console.width
        # The new client starts from the list as it is now, which may be one sent before it came: send the next anyway
        with self._attach_tasks_lock:
            self._last_attach_tasks = None
        with self._input_lock:
            focused = self.tasks.focused
            tasks = list(self.tasks.tasks.values())
            done = [t.last_done for t in tasks if t.last_done is not None]
            items = {t.id: list(t.transcript) for t in tasks}
            cut = {t.id: set(t.cut) for t in tasks}
            withdrawn = dict(self._withdrawn)
        transcripts: dict[str, list[str]] = {}
        # Whose each of those lines is, and the lines only an agent's own view shows, each with how many of the
        # transcript's come before it
        owners: dict[str, list[list[int]]] = {}
        quiet: dict[str, list[dict[str, Any]]] = {}
        for tid, kept in items.items():
            cut[tid] |= trim(kept, 200)
            lines = transcripts[str(tid)] = []
            of = owners[str(tid)] = []
            own = quiet[str(tid)] = []
            for item in kept:
                ansi = self.render_ansi(unwrap(item), width)
                agents = list(item.agents) if isinstance(item, AgentLine) else []
                if is_quiet(item):
                    own.append({"after": len(lines), "ansi": ansi, "agents": agents})
                else:
                    lines.append(ansi)
                    of.append(agents)
        app = self._textual_app
        questions = app.pending_question_infos() if app is not None else []
        return {"tasks": self._attach_tasks(), **self.background().data(), "focused": focused, "questions": questions,
                "withdrawn": withdrawn, "finished": done,
                "transcript": transcripts.get(str(focused), []), "transcripts": transcripts,
                "line_agents": owners, "agent_lines": quiet, "cut": {str(k): sorted(v) for k, v in cut.items()},
                "agents": {str(k): v for k, v in self._attach_agents().items()}}

    def _attach_agents(self) -> dict[int, list[dict[str, Any]]]:
        """Each task's agents bar, for viewers."""
        with self._input_lock:
            running = {t.id: t.activity for t in self.tasks.tasks.values()}
        return {tid: act.agents() if isinstance(act, Activity) else [] for tid, act in running.items()}

    def publish_agents(self) -> None:
        """Tell viewers how each task's agents bar changed since the last time (the app calls this as it redraws)."""
        bus = self._attach_bus()
        attached = bus.attached if bus is not None else 0
        if bus is None or not attached:
            self._sent_agents = (0, {})
            return
        now = self._attach_agents()
        before, sent = self._sent_agents
        self._sent_agents = (attached, now)
        for tid, entries in now.items():
            # A viewer that just came may have a bar from in between two of these
            if entries != sent.get(tid, []) or attached != before:
                bus.publish({"type": "agents", "task": tid, "agents": entries})

    def publish_attach(self, message: dict[str, Any]) -> None:
        if self.reporting is not None and message.get("type") in ("question", "question_answered"):
            self.reporting.wake()
        bus = self._attach_bus()
        if bus is not None and bus.attached:
            bus.publish(message)
            self._publish_tasks()

    def _publish_tasks(self) -> None:
        """Send attached clients the task list, with the counts of shells and monitors, when it changed."""
        bus = self._attach_bus()
        if bus is None or not bus.attached:
            return
        while True:
            tasks = self._attach_tasks()
            with self._attach_tasks_lock:
                if tasks == self._last_attach_tasks:
                    return
                self._last_attach_tasks = tasks
                bus.publish({"type": "tasks", "tasks": tasks,
                             "shell_count": sum(t["shell_count"] for t in tasks),
                             "monitor_count": sum(t["monitor_count"] for t in tasks)})
            # Another thread may have sent a newer list before this one: look again, so the last one sent is current

    def _publish_task_done(self, task: Task, cost: float | None = None,
                           by_agent: dict[str, float] | None = None, questions: int | None = None) -> dict[str, Any]:
        """Tell attached programs a request ended (done, error or stopped), with its answer or error, whether its work
        was merged, what it cost (by agent, so a supervisor sees which one spent the money) and how long it took.
        Returns the message."""
        # What it left going tells a supervisor whether the task wakes itself again
        message: dict[str, Any] = {"type": "task_done", "task": task.id, "status": task.status, "at": time.time(),
                                   **self.background(task).counts()}
        if task.status == "done":
            message["result"] = task.result
        elif task.status == "error":
            message["error"] = task.error
        message.update(task.merge)
        if cost is not None:
            message["cost"] = cost
        if by_agent:
            message["cost_by_agent"] = {name: round(dollars, 6) for name, dollars in by_agent.items()}
        elapsed = getattr(task, "elapsed", None)
        if elapsed:
            message["elapsed"] = round(float(elapsed), 1)
        if questions is not None:
            # How often it interrupted the person (questions and approvals): the attention it cost, to drive down
            message["questions"] = questions
        # Programs read it, and no viewer shows it: the person sees the answer in the transcript, as it is
        message = scrub_value(message)
        # Kept before it's sent: a client attaching now gets it in its snapshot, in the stream, or in both (same `at`).
        # The snapshot is one line with a size limit, so a long answer is cut there
        task.last_done = {**message, **({"result": str(message["result"] or "")[:2000]} if "result" in message else {})}
        self.publish_attach(message)
        return message

    def _notify_session_bus_tasks(self) -> None:
        app = getattr(self, "_textual_app", None)
        bus = getattr(app, "_session_bus", None) if app is not None else None
        if bus is None:
            return
        now = None
        # Another thread may have written what it saw before this one: look again, so the last one written is current
        while (seen := (self._session_bus_tasks(), len(merge_queue.going()))) != now:
            now = seen
            bus.update_tasks(*now)
