# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Unified task state and manager for the interactive terminal chat.

Every conversation/request slot in the terminal chat is a ``Task`` with the same
fields (transcript, activity, queued messages, steering event, pending questions,
session id, and cost tracking). ``TaskManager`` owns the task table, focus
pointer, and thread-safe snapshots for the UI.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any

from rich.text import Text

from modulus.core.brief import Work
from modulus.core.resources.runtime.terminal.background_pane import BackgroundPane, Entry
from modulus.core.resources.runtime.terminal.held import Held
from modulus.core.resources.runtime.terminal.views import AgentLine, AgentView, View, is_quiet, trim, unwrap, whole
from modulus.core.scope import Scope

TRANSCRIPT_MAX_ITEMS = 2000
TITLE_MAX_LEN = 60
# Why the questions of a stopped request are gone, for someone who answers one late
REQUEST_STOPPED = "its request was stopped"


def _clip_title(text: str) -> str:
    line = " ".join(text.strip().split())
    if len(line) <= TITLE_MAX_LEN:
        return line
    return line[: TITLE_MAX_LEN - 3].rstrip() + "..."


@dataclass
class Task:
    """State for one terminal chat task (task 1 is the initial conversation)."""

    id: int
    title: str = ""
    session_id: str = ""
    status: str = "idle"  # "idle" | "running" | "waiting" | "done" | "error" | "stopped"
    event: Any = None
    last: Any = None
    thread: threading.Thread | None = None
    activity: Any = None
    # What was printed, for every view of it: read it with views.whole() or a View's lines()
    transcript: list[Any] = field(default_factory=list)
    # The entry of the agents bar that's shown (None: the whole request), also once the request is over, and the
    # agents whose earliest lines are no longer in the transcript
    view: View | None = None
    cut: set[int] = field(default_factory=set)
    # Its shells and monitors, which come after the agents, and the one that's shown
    pane: BackgroundPane | None = None
    picked: Entry | None = None
    queued: deque[str] = field(default_factory=deque)
    steer_now: threading.Event = field(default_factory=threading.Event)
    selected_queued: int | None = None
    # Automatic messages that came while automatic turns were paused at a limit
    held: Held = field(default_factory=Held)
    # What the agent of a new conversation is told with its first request: the workers that were there (addressing.py)
    left_behind: str = ""
    questions: deque[dict[str, Any]] = field(default_factory=deque)
    # Approvals asked but not put to the person yet, so those that wait at the same moment become one question
    gathering: list[dict[str, Any]] = field(default_factory=list)
    # Held while questions are taken off and put again, when they're in neither of these: a withdrawal in between would
    # miss them. Taken before the chat's own lock, never while holding it
    putting: threading.RLock = field(default_factory=threading.RLock, repr=False)
    # When a question last left the screen without a key pressed here (question_gone). Never is minus infinity: the
    # monotonic clock counts from when the machine started, so there 0 can be a moment ago
    gone_at: float = float("-inf")
    spent: dict[str, Any] = field(
        default_factory=lambda: {"cost": 0.0, "requests": 0, "input": 0, "output": 0}
    )
    started: float = 0.0
    elapsed: float | None = None
    doing: str = ""
    result: str | None = None
    error: str | None = None
    # The task_done message of this conversation's last request, for a client that attaches after it was sent
    last_done: dict[str, Any] | None = None
    # For task_done and the session this one reports to (outcomes.py): what the running request's flow said of its
    # merge, that request and what its run did until its outcome is told, whether that's going on now, the messages from
    # other programs that wait in `queued`, and whether the last outcome said that more follows
    merge: dict[str, Any] = field(default_factory=dict)
    untold: str | None = None
    trace: list[dict[str, Any]] = field(default_factory=list)
    telling: bool = False
    sent: list[str] = field(default_factory=list)
    more_to_come: bool = False
    # The kept message (sent.py) that's off the queue and not claimed yet, and those the running request was given, as
    # (session, message id)
    taken: Any = None
    handling: list[tuple[str, str]] = field(default_factory=list)
    inbox: Any = None
    # What the person's last request here may do without asking (@scope), also in the automatic turns after it
    scope: Scope | None = None
    # The brief its conversation has from the session it reports to, with what was spent on it
    brief: Work | None = None
    # The person's own last messages here, for judging what an automatic turn wants to do (scope.person_said)
    said: list[str] = field(default_factory=list)
    started_by_task: int | None = None
    started_prompt: str = ""
    # Earlier requests for /rewind: {"started": time, "text": first line of the request}
    requests: list[dict[str, Any]] = field(default_factory=list)
    # Whether restoring the session has drawn this task's earlier requests and answers
    history_restored: bool = False
    auto_refusals: deque[str] = field(default_factory=lambda: deque(maxlen=20))

    def next_view(self, background: bool = True) -> bool:
        """
        Show the next entry of the agents bar: the agents, then (with `background`) the shells and the monitors, then
        the whole request again. False when there's nothing to switch to.
        """
        activity = self.activity        # the request's thread clears it when it ends
        if self.picked is not None:
            self._pick(self.pane.after(self.picked) if self.pane is not None else None)
            return True
        if activity is None and self.view is not None:
            # An agent that's still shown after the request
            self.view = None
            return True
        if activity is not None and not activity.on_last_agent():
            return activity.cycle_agent(1)
        first = self.pane.after(None) if background and self.pane is not None else None
        if first is None:
            return activity is not None and activity.cycle_agent(1)
        if activity is not None:
            activity.select(None)
        self._pick(first)
        return True

    def _pick(self, entry: Entry | None) -> None:
        self.picked = entry
        self.view = self.pane.view(entry) if entry is not None and self.pane is not None else None

    def refresh_view(self) -> None:
        """Bring the view up to date with the shells and monitors: back to the whole request when it's cleared."""
        picked = self.picked
        if picked is not None:
            view = self.pane.view(picked) if self.pane is not None else None
            if self.picked == picked:       # not left meanwhile, by a message sent from another thread
                self.view, self.picked = view, picked if view is not None else None
        elif isinstance(self.view, AgentView) and self.pane is not None:
            self.view = replace(self.view, background=bool(self.pane.entries()))

    def stop_picked(self) -> None:
        """Stop the shell or monitor that's shown; nothing when none is."""
        if self.picked is not None and self.pane is not None:
            self.pane.stop(self.picked)

    def show_whole(self) -> None:
        self.picked = None
        self.view, activity = None, self.activity
        if activity is not None:
            activity.select(None)

    def forget_transcript(self) -> None:
        self.transcript.clear()
        self.cut.clear()
        self.view = self.picked = None

    def held_by_question(self) -> bool:
        """Whether a request waits for an answer, to a question that's put or one held back."""
        return bool(self.gathering) or self.has_live_question()

    def question_gone(self) -> None:
        """
        A question was withdrawn, or answered elsewhere: a key meant for it mustn't answer what takes its place, be it
        one that waits already or one put later (request_user_answer). Call it with the chat's lock held.
        """
        self.gone_at = time.monotonic()
        for one in (*self.questions, *self.gathering):
            one["put_at"] = self.gone_at

    def has_live_question(self) -> bool:
        """Whether a request's question is put. One kept from an automatic turn ("kept") holds up nothing."""
        return any("kept" not in asked for asked in self.questions)


def cancel_asked(asked: dict[str, Any]) -> None:
    """Release who waits for a question's answer without one, also those of a question that puts several."""
    for one in (asked, *asked.get("batch", ())):
        one["cancelled"] = one["answered"] = True      # an answer that comes now isn't accepted
        one["answer"] = ""
        if one.get("done") is not None:
            one["done"].set()


class TaskManager:
    """Owns all tasks in a TerminalChat session, focus state, and snapshots."""

    def __init__(
        self,
        chat_session_id: str,
        lock: threading.Lock | threading.RLock | None = None,
        on_stop: Any = None,
    ) -> None:
        self._chat_session_id = chat_session_id
        self._lock = lock or threading.RLock()
        self._on_stop = on_stop
        self.tasks: dict[int, Task] = {}
        self.focused: int = 0
        self.next_id: int = 1

    @property
    def current(self) -> Task:
        """Return the currently focused task."""
        return self.tasks[self.focused]

    def new(self, prompt: str | None = None) -> Task:
        """Create and register a new task. Task 1 uses the chat's session id."""
        with self._lock:
            tid = self.next_id
            self.next_id += 1
            session_id = self._chat_session_id if tid == 1 else f"{self._chat_session_id}-p{tid}"
            title = _clip_title(prompt) if prompt else ""
            task = Task(id=tid, title=title, session_id=session_id)
            self.tasks[tid] = task
            if self.focused not in self.tasks:
                self.focused = tid
            return task

    def focus(self, task_id: int) -> Task | None:
        """Switch focus to task_id if it exists; does not mutate any task's data."""
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None:
                return None
            self.focused = task_id
            return task

    def next(self) -> Task:
        """Focus the next task in id order, wrapping around to the first."""
        with self._lock:
            ids = sorted(self.tasks)
            idx = ids.index(self.focused)
            self.focused = ids[(idx + 1) % len(ids)]
            return self.tasks[self.focused]

    def previous(self) -> Task:
        """Focus the previous task in id order, wrapping around to the last."""
        with self._lock:
            ids = sorted(self.tasks)
            idx = ids.index(self.focused)
            self.focused = ids[(idx - 1) % len(ids)]
            return self.tasks[self.focused]

    def stop(self, task_id: int) -> bool:
        """Cancel a running or waiting task. Returns True if a running task was signalled."""
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None:
                return False
            active = task.status in ("running", "waiting") or task.event is not None
            if not active:
                return False
            if task.event is not None and getattr(task.event, "cancel", None) is not None:
                task.event.cancel.set()
            if task.activity is not None:
                task.activity.stopping = True
            # What was on screen, for on_stop to say it's gone: the lists are empty by then
            shown = [asked["id"] for asked in task.questions if asked.get("id")]
            pending = [*task.questions, *task.gathering]
            task.questions.clear()
            task.gathering.clear()
            # Also remove any questions owned by this task that were routed to another
            # task's queue (e.g., the interim shared Textual question queue).
            for other in self.tasks.values():
                if other.id == task_id or not other.questions:
                    continue
                keep: deque[dict[str, Any]] = deque()
                for asked in other.questions:
                    if asked.get("task_id") == task_id:
                        pending.append(asked)
                        shown += [asked["id"]] if asked.get("id") else []
                    else:
                        keep.append(asked)
                other.questions = keep
            seen: set[int] = set()
            for asked in pending:
                if id(asked) in seen:
                    continue
                seen.add(id(asked))
                cancel_asked(asked)
            task.status = "stopped"
            if task.started:
                task.elapsed = time.monotonic() - task.started
            task.doing = "stopped"
        if self._on_stop is not None:
            self._on_stop(task_id, shown)
        return True

    def dismiss(self, task_id: int) -> bool:
        """Remove a non-running task, unless it is the last remaining task."""
        with self._lock:
            task = self.tasks.get(task_id)
            if task is None or len(self.tasks) <= 1:
                return False
            if task.status in ("running", "waiting"):
                return False
            del self.tasks[task_id]
            if task.inbox is not None:
                task.inbox.cancel_all(close=True)
            if self.focused == task_id:
                ids = sorted(self.tasks)
                below = [i for i in ids if i < task_id]
                self.focused = below[-1] if below else ids[0]
            return True

    def snapshot(self) -> list[dict[str, Any]]:
        """Return a thread-safe snapshot of all tasks for UI rendering."""
        now = time.monotonic()
        with self._lock:
            rows: list[dict[str, Any]] = []
            for tid in sorted(self.tasks):
                task = self.tasks[tid]
                if task.elapsed is not None:
                    elapsed: float | None = task.elapsed
                elif task.started:
                    elapsed = max(0.0, now - task.started)
                else:
                    elapsed = None
                rows.append({
                    "id": task.id,
                    "title": task.title,
                    "prompt": task.title,
                    "session_id": task.session_id,
                    "status": task.status,
                    "focused": task.id == self.focused,
                    "elapsed": elapsed,
                    "doing": task.doing,
                    "live_text": "",
                    "events": [],
                    "history": whole(task.transcript),
                    "result": task.result,
                    "error": task.error,
                    "input_tokens": int(task.spent.get("input", 0)),
                    "output_tokens": int(task.spent.get("output", 0)),
                    "cost": float(task.spent.get("cost", 0.0)),
                    "activity": task.activity,
                    "questions_waiting": sum(
                        1 for q in task.questions if q.get("task_id", task.id) == task.id
                    ),
                })
            return rows


def _to_renderable(objects: tuple[Any, ...], sep: str = " ", style: str | None = None) -> Any:
    """Convert console.print() arguments to a single Rich renderable."""
    if not objects:
        return Text("")
    if len(objects) == 1:
        obj = objects[0]
        if isinstance(obj, str):
            return Text(obj, style=style or "")
        return obj
    parts: list[Any] = []
    for i, obj in enumerate(objects):
        if i > 0 and sep:
            parts.append(sep)
        parts.append(obj if isinstance(obj, (str, Text)) else str(obj))
    renderable = Text.assemble(*parts)
    if style:
        renderable.stylize(style)
    return renderable


class _TaskConsole:
    """Per-task console proxy: always appends to task.transcript, and writes to screen when focused."""

    def __init__(self, chat: Any, task: Task) -> None:
        self._chat = chat
        self._task = task

    @property
    def width(self) -> int:
        return self._chat.console.width

    @property
    def height(self) -> int:
        return self._chat.console.height

    @property
    def is_terminal(self) -> bool:
        return self._chat.console.is_terminal

    @property
    def file(self) -> Any:
        return self._chat.console.file

    def print(self, *objects: Any, sep: str = " ", end: str = "\n", style: str | None = None, **kwargs: Any) -> None:
        if self._add(_to_renderable(objects, sep=sep, style=style)):
            self._chat.console.print(*objects, sep=sep, end=end, style=style, **kwargs)

    def print_from(self, agents: tuple[int, ...], *objects: Any, quiet: bool = False) -> None:
        """Print a line that belongs to `agents`; a `quiet` one is only for their own views."""
        if self._add(AgentLine(_to_renderable(objects), agents, quiet)) and not quiet:
            self._chat.console.print(*objects)

    def hook(self, name: str) -> Any:
        """The chat's function `name` (`rounds`, ...), for what prints here; None when it has none."""
        return self._chat._hook(name)

    def _add(self, item: Any) -> bool:
        """Keep a line, and show it where it belongs. True when that's left to a plain console (no Textual app)."""
        renderable, quiet = unwrap(item), is_quiet(item)
        app = getattr(self._chat, "_textual_app", None)
        with self._chat._input_lock:
            transcript = self._task.transcript
            transcript.append(item)
            self._task.cut |= trim(transcript, TRANSCRIPT_MAX_ITEMS)
            is_focused = self._task.id == self._chat.tasks.focused
            gen = app._transcript_gen if (is_focused and app is not None) else None
            view = getattr(app, "_shown_view", None)
        bus = self._chat._attach_bus() if hasattr(self._chat, "_attach_bus") else None
        if bus is not None and bus.attached:
            # A type of its own for the quiet ones: a program that follows the transcript doesn't take them for it
            self._chat.publish_attach({"type": "agent_line" if quiet else "line", "task": self._task.id,
                                       "ansi": self._chat.render_ansi(renderable, self._chat.console.width),
                                       **({"agents": list(item.agents)} if isinstance(item, AgentLine) else {})})
        if not is_focused:
            return False
        if app is None:
            return True
        if view.shows(item) if view is not None else not quiet:
            app.write_transcript_only(renderable, gen=gen)
        return False

    def clear(self) -> None:
        self._task.forget_transcript()
        if self._task.id == self._chat.tasks.focused:
            app = getattr(self._chat, "_textual_app", None)
            if app is not None:
                app.clear_transcript()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._chat.console, name)
