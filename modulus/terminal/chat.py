# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The terminal chat: `TerminalChat`, what it holds and how it starts and ends (`run`), with the task inboxes, background
work and saved state its parts share. What it does is in mixins, one per subject (host.py says what they expect of it).
"""

import os
import secrets
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from modulus.core.resources.attachments import ImageStore
from modulus.core.resources.background import Background, Monitor, background_of, stop_one, together
from modulus.core.sessions.addresses import Claim
from modulus.terminal.commands import settings_commands
from modulus.terminal.commands.btw import BtwMixin
from modulus.terminal.commands.builtin import CommandsMixin
from modulus.terminal.commands.changes import ChangesMixin
from modulus.terminal.input.ask import AskMixin
from modulus.terminal.input.draft import InputMixin
from modulus.terminal.input.paste import _PasteStore
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.background_pane import BackgroundPane
from modulus.terminal.screen.formatting import ACCENT, shorten_home
from modulus.terminal.screen.listening import Listening
from modulus.terminal.screen.terminal_status import TerminalReports, restart_command
from modulus.terminal.screen.view_state import TerminalViewState
from modulus.terminal.sessions import addressing
from modulus.terminal.sessions.delivery import DeliveryMixin
from modulus.terminal.sessions.outcomes import OutcomesMixin
from modulus.terminal.sessions.questions import QuestionsMixin
from modulus.terminal.sessions.reporting import Reporting, taken_in
from modulus.terminal.sessions.sent import SentMessages
from modulus.terminal.sessions.viewers import ViewersMixin
from modulus.terminal.tasks.request import RequestMixin
from modulus.terminal.tasks.restore import RestoreMixin
from modulus.terminal.tasks.runner import TaskRunnerMixin
from modulus.terminal.tasks.task import REQUEST_STOPPED, Task, TaskManager, _TaskConsole

# The most of a background shell's output its view is given: a line can be megabytes
MAX_OUTPUT_CHARS = 20_000


def _last_lines(background: Background, shell_id: str, lines: int) -> str | None:
    """The last lines a shell printed; None when it isn't listed (any more)."""
    shell = next((s for s in background.shells if s.id == shell_id), None)
    return shell.tail(lines)[-MAX_OUTPUT_CHARS:] if shell is not None else None


def run_headless(app) -> object:
    """
    Run the chat app without a terminal, until it's told to stop: SIGTERM (`modulus stop`) and SIGINT end it the
    way /quit does, so background commands are stopped and the session leaves the live list.
    """

    def stop(signum, frame) -> None:
        app.call_later(app._begin_quit)
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        return app.run(headless=True)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


class TerminalChat(InputMixin, RequestMixin, TaskRunnerMixin, RestoreMixin, DeliveryMixin, QuestionsMixin, ViewersMixin,
                   OutcomesMixin, BtwMixin, CommandsMixin, ChangesMixin, AskMixin):
    # The session that started this one as its worker (`--reports-to`); None: the one saved with this session, if any
    reports_to: str | None = None
    # What people and agents may call the chat in place of its address (--name)
    name: str = ""
    # The conversation, once it isn't the same id as the address any more, and the hold this process has on the address
    _conversation: str | None = None
    claimed: Claim | None = None
    # Whether the conversation is saved with this chat's address: once it's claimed, and not while the conversation is
    # open in another chat too
    owns_address = False
    # While /sessions turns to another conversation: its tasks aren't here yet, so none are saved (addressing.switch)
    turning = False
    # What goes between this session and its coordinator or workers, while others can reach it
    reporting: Reporting | None = None
    # Who gets the person's next message, for the status line, when the flow says so
    listening: Listening | None = None
    # The command the terminal was last told to start this chat again with
    _announced_restart: list[str] | None = None

    def __init__(self, source, node: str, console: Console | None = None,
                 read: Callable[[], str | None] | None = None, session_id: str | None = None,
                 first_message: str | None = None, headless: bool = False, reports_to: str | None = None,
                 notes: Callable[[], list[str]] | None = None, name: str = ""):
        self.source = source
        self.name = name
        # Gives the lines for the person from what started the chat, called when the banner shows them
        self.notes = notes
        self.reports_to = reports_to
        # Requests that another session's agent sent as input and that haven't begun: not the person's words
        self._from_agents: list[str] = []
        # What other sessions and programs sent, on disk until it's handled
        self.sent = SentMessages(self)
        # No terminal (`modulus start`): the full chat runs, driven only over the session bus
        self.headless = headless
        # Sent as if typed, once the chat is up (`modulus --message`): a session started from a script or another
        # agent gets its task without anyone typing it
        self.first_message = (first_message or "").strip() or None
        self.node = node
        self.console = console or Console(highlight=False)
        self.read = read or self._read
        # A given session carries on an earlier conversation (with persisted conversation memory). Its id is the chat's
        # address too, until it gets its own (addressing.take)
        self.session_id = session_id or secrets.token_hex(6)
        self.show_thinking = True
        self.interactive = sys.stdin.isatty() and self.console.is_terminal
        # Tab status and restart for terminals that support them (Rex), written only to a real terminal
        self.reports = TerminalReports(self.console.file)
        # Spending limits set with /budget (None: the flows' own max_cost; no limit for the session),
        # and what this chat has spent, for /cost
        self.request_limit: float | None = None
        self.session_limit: float | None = None
        self.spent = {"cost": 0.0, "requests": 0, "input": 0, "output": 0, "agents": {}}
        # Messages typed while a reply is running, and any unsubmitted draft carried into the next prompt
        self._input_lock = threading.RLock()
        self.tasks = TaskManager(
            self.session_id,
            lock=self._input_lock,
            on_stop=self._on_task_stopped,
        )
        self.tasks.new()
        self._view = TerminalViewState()
        self._draft: str = ""
        self._saved_draft: str = ""
        self._pastes = _PasteStore()
        self._images = ImageStore()
        self._in_paste = False
        self._paste_buf = ""
        self._immediate_commands: deque[str] = deque()
        self._btw_seq: int = 0
        self._cursor: int = 0
        self._history: list[str] = self._load_history()
        self._history_idx: int | None = None
        self._history_saved: str = ""
        self._slash_idx: int = 0
        self._slash_dismissed: bool = False
        self._last_esc_at: float = 0.0
        # Whether messages are read line by line from a pipe or a script (_loop), not typed in the full-screen chat
        self._piped: bool = False
        self._textual_app: Any = None
        self._on_inbox_deliver: Any = None
        self._notifier: Any = None
        # The task list as last sent to attached clients, and the lock that keeps the two the same
        self._last_attach_tasks: list[dict[str, Any]] | None = None
        self._attach_tasks_lock = threading.Lock()
        # The questions that were open and then taken back, and why, by the id they were published with
        self._withdrawn: dict[str, str] = {}

    @property
    def conversation(self) -> str:
        """The id of the chat's conversation, which /new changes. `session_id` is its address, which stays."""
        return self._conversation or self.session_id

    def hold(self, address: str, conversation: str, owns: bool) -> None:
        """Go on with a conversation at an address, which is saved as the conversation's when the chat `owns` it."""
        with self._input_lock:
            self.session_id, self._conversation, self.owns_address = address, conversation, owns

    def _session_context(self, task_id: int) -> AbstractContextManager[None]:
        """What tells the tools of a task which session they run in."""
        from modulus.core.sessions.bus import with_session_context

        with self._input_lock:
            address, conversation = self.session_id, self.conversation
        return with_session_context(address, task_id, os.environ.get("MODULUS_CWD") or os.getcwd(), conversation)

    @property
    def _in_watch(self) -> bool:
        return self._view.in_watch

    @_in_watch.setter
    def _in_watch(self, value: bool) -> None:
        self._view.in_watch = value

    @property
    def _selected_task(self) -> int | None:
        return self._view.selected_task

    @_selected_task.setter
    def _selected_task(self, value: int | None) -> None:
        self._view.selected_task = value

    @property
    def last(self) -> Any:
        return self.tasks.current.last

    @last.setter
    def last(self, value: Any) -> None:
        self.tasks.current.last = value

    @property
    def _queued(self) -> deque[str]:
        return self.tasks.current.queued

    @_queued.setter
    def _queued(self, value: deque[str]) -> None:
        self.tasks.current.queued = value

    @property
    def _steer_now(self) -> threading.Event:
        return self.tasks.current.steer_now

    @_steer_now.setter
    def _steer_now(self, value: threading.Event) -> None:
        self.tasks.current.steer_now = value

    @property
    def _active_activity(self) -> Activity | None:
        return self.tasks.current.activity

    @_active_activity.setter
    def _active_activity(self, value: Activity | None) -> None:
        self.tasks.current.activity = value

    @property
    def _selected_queued(self) -> int | None:
        return self.tasks.current.selected_queued

    @_selected_queued.setter
    def _selected_queued(self, value: int | None) -> None:
        self.tasks.current.selected_queued = value

    @property
    def _btw_panel(self) -> dict[str, Any] | None:
        return self._view.btw_panel

    @_btw_panel.setter
    def _btw_panel(self, value: dict[str, Any] | None) -> None:
        self._view.btw_panel = value

    @property
    def deployment(self):
        return self.source.deployment

    # ---------- the welcome box and input ----------

    def banner(self) -> None:
        from modulus.terminal.screen import formatting

        deployment = self.deployment
        # The flow's own setting commands complete like the built-in ones
        try:
            formatting.EXTRA_HELP[:] = settings_commands.help_rows(self)
        except Exception:
            formatting.EXTRA_HELP[:] = []
        node = deployment.config.nodes.get(self.node)
        title = str(node.params.get("title") or self.node) if node else self.node
        info = next((n for n in deployment.info()["nodes"] if n["name"] == self.node), {})
        models = []
        for flow in deployment.flows.values():
            for name in flow.agent_names():
                agent = flow.agents.get(name)
                if agent is not None:
                    models.append(f"{name} · {agent.llm.get_model()}")
        body = Text.assemble(("✻ ", ACCENT), (title, "bold"), "\n\n",
                             ("deployment ", "dim"), deployment.name,
                             ("  flows ", "dim"), " → ".join(info.get("flows") or []) or "—", "\n",
                             ("agents ", "dim"), ", ".join(dict.fromkeys(models)) or "—", "\n",
                             ("project ", "dim"), shorten_home(deployment.root.resolve()))
        self.console.print(Panel(body, border_style=ACCENT, padding=(0, 1), expand=False))
        self.console.print(Text("  /help for commands · ctrl+c pauses a reply · ctrl+d quits", style="dim"))
        for note in self.notes() if self.notes else []:
            self.console.print(Text(f"  {note}", style="yellow"))
        unfinished = self._resumable()
        if unfinished:
            self.console.print(Text(f"  {len(unfinished)} unfinished run{'s' if len(unfinished) > 1 else ''}: /runs to "
                                    f"see {'them' if len(unfinished) > 1 else 'it'}, /resume to carry on", style="yellow"))
        self.console.print()

    def run(self) -> None:
        deployment = self.deployment
        node = deployment.config.nodes.get(self.node)
        self.reports.title = str(node.params.get("title") or self.node) if node else self.node
        self._announce_restart()
        self.reports.status("idle")
        use_textual = self.interactive and self.read == self._read
        try:
            if self.headless:
                from modulus.terminal.screen.textual_app import ModulusTerminalApp
                left_on_purpose = bool(run_headless(ModulusTerminalApp(self)))
            elif use_textual:
                from modulus.terminal.screen.textual_app import ModulusTerminalApp
                # Enable Textual mouse capture so mouse wheel scrolls #transcript instead of
                # the terminal translating scroll events into Up/Down history keys in alt-screen.
                left_on_purpose = bool(ModulusTerminalApp(self).run(mouse=True))
            else:
                self._piped = True
                self.console.clear()
                self.banner()
                self._restore_tasks()
                if self.first_message:
                    if first := self.without_agents_scope(self.first_message):
                        self._queued.append(first)
                    self.first_message = None
                left_on_purpose = self._loop()
            if left_on_purpose:
                # Left on purpose (not the terminal closing): nothing to start again
                self.reports.clear_resume()
                default_hint = f"modulus run {deployment.name} --resume {{session}}"
                hint_tpl = str(node.params.get("resume_command") or default_hint) if node else default_hint
                self.console.print(Text("Resume this session with:", style="dim"))
                self.console.print(hint_tpl.format(session=self.conversation))
        finally:
            for line in self._untold_at_close:
                print(f"[modulus] warning: {line}", file=sys.stderr)
            self.reports.clear_status()

    def _announce_restart(self, again: bool = False) -> None:
        """
        Tell a terminal that restarts how to open this chat again, in the folder it was started in. A worker comes
        back as the session it is now, because the session it reports to is saved with that. `again`: the session
        changed, so tell a terminal that was told before.
        """
        if (again and self._announced_restart is None) or not self.reports.can_resume:
            return
        argv = restart_command(str(self.deployment.root), self.deployment.name)
        if self.reports_to:
            argv += ["--resume", self.conversation]
        if argv != self._announced_restart:
            self._announced_restart = argv
            self.reports.resume(argv, os.environ.get("MODULUS_CWD"))

    def _loop(self) -> bool:
        """Read and handle messages from a pipe or a script, one task at a time, until they end. True when it was left on purpose."""
        self._piped = True
        interrupted = float("-inf")
        while True:
            with self._input_lock:
                if self._selected_queued is not None:
                    self._commit_selected_queued(delete_if_empty=False)
                    self._selected_queued = None
                    self._draft, self._saved_draft = self._saved_draft, ""
                imm_cmd = self._immediate_commands.popleft() if self._immediate_commands else None
                queued_text = self._queued.popleft() if (imm_cmd is None and self._queued) else None
            if imm_cmd is not None:
                if not self.handle(self._pastes.expand(imm_cmd).strip()):
                    return True
                continue
            if queued_text is not None:
                text = queued_text
                if text.strip():
                    lines = text.splitlines() or [text]
                    self.console.print(Text("> " + "\n  ".join(lines), style="bold"))
                if not self.handle(self._pastes.expand(text).strip()):
                    return True
                continue
            try:
                text = self.read()
            except KeyboardInterrupt:
                if time.monotonic() - interrupted < 2:
                    self.console.print()
                    return True
                interrupted = time.monotonic()
                self.console.print(Text("\n  Press Ctrl+C again to quit", style="dim"))
                continue
            except EOFError:
                text = None
            if text is None:
                self.console.print()
                return True
            self._record_history(text.strip(), persist=False)
            if not self.handle(text.strip()):
                return True

    def send(self, text: str):
        """Send a message through the terminal node for the focused task."""
        return self.run_request(self.tasks.current, text)

    def _drain_task_interjections(self, task: Task) -> list[str]:
        """
        Pop the queued messages the person typed here (not commands) for the running request to take in. Input from
        `modulus send` or an attached viewer stays queued for a request of its own, as deliver_attached_input
        promises: taken in mid-request, it could land in an agent that can't act on it (the one writing the commit
        message) and be gone with that request, as a coordinating session's task once was. So do workers' reports, and
        the notes of other sessions, which come with the tool results (SentMessages.notes).
        """
        with self._input_lock:
            task.steer_now.clear()
            if task.selected_queued is not None and task.id == self.tasks.focused:
                return []
            at = taken_in(task.queued, self._pastes.expand)
            take = [self._pastes.expand(task.queued[i]).strip() for i in at]
            task.queued = deque(item for i, item in enumerate(task.queued) if i not in at)
            self._person_said(task, *take)
            return take

    def _on_task_stopped(self, task_id: int, shown: list[str]) -> None:
        self.questions_withdrawn(shown, REQUEST_STOPPED)
        app = self._textual_app
        if app is not None:
            app.cancel_task_questions(task_id)

    def _any_task_waiting(self) -> bool:
        with self._input_lock:
            return any(t.status == "waiting" for t in self.tasks.tasks.values())

    def _update_task_reports(self, message: str = "", *, force: bool = False) -> None:
        """Update OSC 7501 status and OSC 0 window title from the focused task and other active tasks."""
        with self._input_lock:
            snap = self.tasks.snapshot()
            focused_id = self.tasks.focused
        self.reports.multi_task_status(snap, focused_id=focused_id, message=message, force=force)

    def _task_reports_proxy(self):
        """Guard Activity's reports so a running task never overwrites another task's blocked status."""
        chat = self

        class _Proxy:
            def status(self, state: str, message: str = "", **kwargs) -> None:
                if state != "blocked" and chat._any_task_waiting():
                    return
                if state == "working":
                    chat._update_task_reports(message=message, force=bool(kwargs.get("force", False)))
                    return
                chat.reports.status(state, message, **kwargs)

        return _Proxy()

    # ---------- settings, notifications and task inboxes ----------

    def _deployment_var(self, name: str) -> str | None:
        """Read a config variable from deployment/project `[vars]`, falling back to the environment."""
        raw_vars = getattr(self.deployment, "vars", None)
        if not isinstance(raw_vars, dict):
            proj_vars = getattr(getattr(self.deployment, "project", None), "vars", None)
            if isinstance(proj_vars, dict):
                raw_vars = proj_vars
            elif proj_vars is not None and isinstance(getattr(proj_vars, "values", None), dict):
                raw_vars = proj_vars.values
            else:
                raw_vars = {}
        val = raw_vars.get(name) if isinstance(raw_vars, dict) else None
        if val is None:
            val = os.environ.get(name)
        return None if val is None else str(val)

    def _auto_limits(self) -> tuple[int, float]:
        """Return (max_turns_per_hour, max_auto_cost_usd) from [vars] or env."""
        from modulus.core.resources.inbox import (
            DEFAULT_MAX_AUTO_COST_USD,
            DEFAULT_MAX_AUTO_TURNS_PER_HOUR,
        )

        def _get(name: str, default: float) -> float:
            raw = self._deployment_var(name)
            if raw is None or raw.strip() == "":
                return default
            try:
                return float(raw)
            except (TypeError, ValueError):
                return default

        turns = int(_get("AUTO_MAX_TURNS_PER_HOUR", DEFAULT_MAX_AUTO_TURNS_PER_HOUR))
        cost = float(_get("AUTO_MAX_COST", DEFAULT_MAX_AUTO_COST_USD))
        return turns, cost

    def _get_notifier(self) -> Any:
        """Return the per-chat Notifier, configured from [vars] or env."""
        if self._notifier is None:
            from modulus.core.resources.notify import (
                Notifier,
                default_subtitle,
                parse_enabled,
                parse_max_per_hour,
            )

            self._notifier = Notifier(
                subtitle=default_subtitle(),
                reports=self.reports,
                enabled=parse_enabled(self._deployment_var("NOTIFY_PERSON")),
                max_per_hour=parse_max_per_hour(self._deployment_var("NOTIFY_PERSON_MAX_PER_HOUR")),
                publish=self.publish_attach,
            )
        return self._notifier

    def _ensure_task_inbox(self, task: Task) -> Any:
        from modulus.core.resources.inbox import TaskInbox

        if task.inbox is None:
            max_turns, max_cost = self._auto_limits()
            task.inbox = TaskInbox(
                lambda msg, t=task: self._deliver_automatic(t, msg),
                max_turns_per_hour=max_turns,
                max_auto_cost=max_cost,
                on_change=self._background_changed,
                on_question=lambda kept, t=task: self._question_kept(t, kept),
                on_end=lambda monitor, t=task: self._monitor_ended(t, monitor),
                withdraw_fn=lambda msg, t=task: self._withdraw_automatic(t, msg),
                take_back=lambda qid, reason, t=task: self._take_back(t, qid, reason),
                live_questions=lambda t=task: self._live_questions(t),
            )
            task.pane = BackgroundPane(lambda: self.background(task).data(),
                                       lambda shell, lines: _last_lines(self.background(task), shell, lines) or "",
                                       lambda entry: stop_one(self.background(task), *entry))
            self._listen_for_claude(task)
        return task.inbox

    def background(self, task: Task | None = None) -> Background:
        """The shells and monitors of a task, or of the whole session."""
        if task is not None:
            return background_of(task.inbox)
        with self._input_lock:
            inboxes = [t.inbox for t in sorted(self.tasks.tasks.values(), key=lambda t: t.id)]
        return together(background_of(inbox) for inbox in inboxes)

    def _task_background(self, task_id: int) -> Background:
        with self._input_lock:
            task = self.tasks.tasks.get(task_id)
        if task is None:
            raise ValueError(f"no task #{task_id}")
        return self.background(task)

    def stop_background(self, task_id: int, kind: str, id: str) -> str:
        """Stop a task's shell or monitor for the person, and say how it went (blocks until it's over)."""
        return stop_one(self._task_background(task_id), kind, id)

    def shell_output(self, task_id: int, shell_id: str, lines: int) -> str:
        """The last lines a task's shell printed."""
        output = _last_lines(self._task_background(task_id), shell_id, lines)
        if output is None:
            raise ValueError(f"no shell {shell_id} in task #{task_id}")
        return output

    def _background_changed(self) -> None:
        """A task's shells, monitors or kept questions changed: tell attached clients, and save it."""
        self._publish_tasks()
        self._save_session_tasks()

    def _monitor_ended(self, task: Task, monitor: Monitor) -> None:
        reason = monitor.ended["reason"] if monitor.ended else ""
        _TaskConsole(self, task).print(Text(f"  {monitor.name} ended: {reason}", style="dim"))

    def _listen_for_claude(self, task: Task) -> None:
        """
        Let Claude Code sessions on this machine message the task (CLAUDE_LISTEN, on unless set to "off"): a
        message wakes it, marked as from a Claude session rather than the person. Its address is in the
        live-session list (modulus events --list), where a Claude session finds it.
        """
        setting = os.environ.get("MODULUS_CLAUDE_LISTEN") or self._deployment_var("CLAUDE_LISTEN") or "on"
        if task.inbox is None or str(setting).lower() in ("off", "false", "no"):
            return
        from modulus.core.sessions import claude_peer

        folder = os.path.basename(os.environ.get("MODULUS_CWD") or os.getcwd()) or "modulus"
        name = f"Modulus {folder} #{task.id}" + (f" ({task.title})" if task.title else "")
        try:
            claude_peer.listen_on_inbox(task.inbox, name)
        except (OSError, claude_peer.ClaudePeerError) as exc:
            print(f"[modulus] warning: not listening for Claude sessions: {exc}", file=sys.stderr)
            return
        self._notify_session_bus_tasks()

    def claude_address(self, task: Task) -> str | None:
        """Where Claude sessions reach this task, while it listens."""
        from modulus.core.sessions import claude_peer

        entry = claude_peer.inbox_listener(task.inbox) if task.inbox is not None else None
        return entry["listener"].address if entry is not None else None

    def _save_session_tasks(self, snippet: str | None = None) -> None:
        """Persist the current task list (including pending watchers and auto-work counters)."""
        if not getattr(self.deployment, "name", ""):
            return
        with self._input_lock:
            if self.turning:
                return
            tasks_snapshot = sorted(self.tasks.tasks.values(), key=lambda t: t.id)
            conversation, reports_to = self.conversation, self.reports_to
        task_list: list[dict[str, Any]] = []
        for t in tasks_snapshot:
            entry: dict[str, Any] = {"id": t.id, "title": t.title, "session_id": t.session_id}
            if t.inbox is not None:
                inbox_state = t.inbox.export_state()
                if inbox_state.get("watchers"):
                    entry["watchers"] = inbox_state["watchers"]
                if inbox_state.get("questions"):
                    entry["questions"] = inbox_state["questions"]
                if inbox_state.get("auto_turn_times") or inbox_state.get("auto_cost"):
                    entry["auto_limits"] = {
                        "turn_times": inbox_state.get("auto_turn_times", []),
                        "cost": inbox_state.get("auto_cost", 0.0),
                    }
            if held := t.held.data():
                entry["held"] = held
            if t.left_behind:
                entry["left_behind"] = t.left_behind
            if t.requests:
                entry["requests"] = t.requests[-50:]
            if t.scope is not None:
                entry["scope"] = t.scope.to_dict()
            if t.brief is not None:
                entry["brief"] = t.brief.to_dict()
            if t.said:
                entry["said"] = list(t.said)
            task_list.append(entry)
        addressing.remember(self, conversation, snippet=snippet, tasks=task_list, reports_to=reports_to)
        self._notify_session_bus_tasks()
