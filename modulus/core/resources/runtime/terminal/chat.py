# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import codecs
import io
import os
import queue
import secrets
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from modulus.core import merge_queue, messages, scope
from modulus.core.addresses import Claim
from modulus.core.brief import Work, with_brief
from modulus.core.brief import read as read_brief
from modulus.core.crash import scrub_value
from modulus.core.messages import DROPPED
from modulus.core.resources.agent.budget import Budget
from modulus.core.resources.attachments import ImageStore, with_images
from modulus.core.resources.background import Background, Monitor, background_of, stop_one, together
from modulus.core.resources.human import (
    asking,
    batch_answers,
    batch_question,
    question_summary,
    steering,
    worker_info,
)
from modulus.core.resources.inbox import AUTOMATIC_PREFIX, is_automatic
from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.terminal import addressing, jobs, settings_commands
from modulus.core.resources.runtime.terminal.activity import Activity
from modulus.core.resources.runtime.terminal.ask import AskMixin
from modulus.core.resources.runtime.terminal.background_pane import BackgroundPane
from modulus.core.resources.runtime.terminal.btw import BtwMixin
from modulus.core.resources.runtime.terminal.commands import CommandsMixin
from modulus.core.resources.runtime.terminal.formatting import (
    ACCENT,
    _handle_live_resize,
    duration,
    shorten_home,
    tokens,
)
from modulus.core.resources.runtime.terminal.input import InputMixin
from modulus.core.resources.runtime.terminal.listening import Listening
from modulus.core.resources.runtime.terminal.listening import name as listening_name
from modulus.core.resources.runtime.terminal.outcomes import OutcomesMixin, quoted
from modulus.core.resources.runtime.terminal.paste import _PasteStore
from modulus.core.resources.runtime.terminal.reporting import Reporting, ReportNotice
from modulus.core.resources.runtime.terminal.sent import (
    AttachedText,
    SentMessages,
    SentText,
    priority_of,
    put,
    take_off,
    with_id,
)
from modulus.core.resources.runtime.terminal.task import REQUEST_STOPPED, Task, TaskManager, _clip_title, _TaskConsole
from modulus.core.resources.runtime.terminal.task_runner import TaskRunnerMixin
from modulus.core.resources.runtime.terminal.view_state import TerminalViewState
from modulus.core.resources.runtime.terminal.views import AgentLine, is_quiet, trim, unwrap
from modulus.core.resources.runtime.terminal_protocols import TerminalReports, restart_command

# How long the first of several tools run side by side waits for the others' approvals, in seconds: too short to feel
GATHER_SECONDS = 0.25
# The most of a background shell's output its view is given: a line can be megabytes
MAX_OUTPUT_CHARS = 20_000
# How many withdrawn questions are remembered, to tell someone who answers one late
MAX_WITHDRAWN = 50
# How a message starts that the person (or, in a worker, the session it reports to) didn't send
NOT_THE_PERSONS = ("[automatic]", "[agent-started", "[from session ")


def _last_lines(background: Background, shell_id: str, lines: int) -> str | None:
    """The last lines a shell printed; None when it isn't listed (any more)."""
    shell = next((s for s in background.shells if s.id == shell_id), None)
    return shell.tail(lines)[-MAX_OUTPUT_CHARS:] if shell is not None else None


def run_headless(app) -> object:
    """
    Run the chat app without a terminal, until it's told to stop: SIGTERM (`modulus stop`) and SIGINT end it the
    way /quit does, so background commands are stopped and the session leaves the live list.
    """
    import signal

    def stop(signum, frame) -> None:
        app.call_later(app._begin_quit)
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        return app.run(headless=True)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

class TerminalChat(InputMixin, TaskRunnerMixin, OutcomesMixin, BtwMixin, CommandsMixin, AskMixin):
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
        self._in_legacy_loop: bool = False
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
        from modulus.core.session_bus import with_session_context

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
        from modulus.core.resources.runtime.terminal import formatting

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
        use_textual = (
            self.interactive
            and self.read == self._read
            and os.environ.get("MODULUS_TUI_LEGACY") != "1"
        )
        try:
            if self.headless:
                from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
                left_on_purpose = bool(run_headless(ModulusTerminalApp(self)))
            elif use_textual:
                from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
                # Enable Textual mouse capture so mouse wheel scrolls #transcript instead of
                # the terminal translating scroll events into Up/Down history keys in alt-screen.
                left_on_purpose = bool(ModulusTerminalApp(self).run(mouse=True))
            else:
                self._in_legacy_loop = True
                try:
                    self.console.clear()
                    self.banner()
                    self._restore_tasks()
                    if self.first_message:
                        if first := self.without_agents_scope(self.first_message):
                            self._queued.append(first)
                        self.first_message = None
                    left_on_purpose = self._loop()
                finally:
                    self._in_legacy_loop = False
            if left_on_purpose:
                # Left on purpose (not the terminal closing): nothing to start again
                self.reports.clear_resume()
                default_hint = f"modulus run {deployment.name} --resume {{session}}"
                hint_tpl = str(node.params.get("resume_command") or default_hint) if node else default_hint
                self.console.print(Text("Resume this session with:", style="dim"))
                self.console.print(hint_tpl.format(session=self.conversation))
        finally:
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
        """Read and handle messages until the user leaves. True when they chose to."""
        self._in_legacy_loop = True
        try:
            return self._legacy_loop()
        finally:
            self._in_legacy_loop = False

    def _legacy_loop(self) -> bool:
        """Single-task legacy input loop."""
        interrupted = 0.0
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
            persist = self.interactive or self._textual_app is not None
            if persist and self.read == self._read:
                session = getattr(self, "_session", None)
                if session is not None and hasattr(getattr(session, "history", None), "filename"):
                    persist = False
            self._record_history(text.strip(), persist=persist)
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
        message) and be gone with that request, as a coordinating session's task once was. So do workers' reports.
        """
        with self._input_lock:
            task.steer_now.clear()
            if task.selected_queued is not None and task.id == self.tasks.focused:
                return []
            take: list[str] = []
            keep: deque[str] = deque()
            while task.queued:
                item = task.queued.popleft()
                expanded = self._pastes.expand(item).strip()
                if scope.split(expanded)[0]:
                    # It starts a job of its own, which what was typed after it is about
                    keep.extend([item, *task.queued])
                    break
                if not expanded or expanded.startswith(("/", "!")) or isinstance(item, (AttachedText, ReportNotice)) \
                        or priority_of(item) in (messages.NEXT, messages.IDLE):
                    keep.append(item)
                elif self.sent.joins(task, item):
                    take.append(expanded)
            task.queued = keep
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

    def _auto_limits(self) -> tuple[int, float, int]:
        """Return (max_turns_per_hour, max_auto_cost_usd, max_agent_tasks) from [vars] or env."""
        from modulus.core.resources.inbox import (
            DEFAULT_MAX_AGENT_TASKS,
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
        tasks = int(_get("MAX_AGENT_TASKS", DEFAULT_MAX_AGENT_TASKS))
        return turns, cost, tasks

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
            max_turns, max_cost, _ = self._auto_limits()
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
        from modulus.core import claude_peer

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
        from modulus.core import claude_peer

        entry = claude_peer.inbox_listener(task.inbox) if task.inbox is not None else None
        return entry["listener"].address if entry is not None else None

    def _make_task_spawner(self, task: Task):
        return lambda prompt, title="": self.start_agent_task(prompt, title=title, parent_task_id=task.id)

    def _deliver_automatic(self, task: Task, text: str) -> None:
        if task.inbox is not None:
            reason = task.inbox.check_auto_limit()
            if reason is not None:
                # Reports wait in the mailbox, and their notice comes again and again
                holds = not isinstance(text, ReportNotice)
                if holds:
                    with self._input_lock:
                        task.held.add(text)
                self.say_paused(task, reason, save=holds)
                return
        hook = None
        with self._input_lock:
            if task.id not in self.tasks.tasks:
                return
            task.queued.append(text)
            hook = self._on_inbox_deliver
        if hook is not None:
            hook(task)

    def say_paused(self, task: Task, reason: str, save: bool = True) -> None:
        """Say once that a task's automatic turns are paused, and (with `save`) save what waits for them."""
        if task.inbox.mark_paused_notified():
            _TaskConsole(self, task).print(Text(
                f"  automatic wake-ups paused: {reason}; they wait until the limit allows them or you write; "
                "/watchers to see them", style="yellow"))
            self._get_notifier().notify_auto(task.id, f"automatic wake-ups paused: {reason}", urgency="high")
            self._push(task, f"Its automatic wake-ups are paused ({reason}): they wait until the limit allows them, or "
                             "until it gets a request.")
        if save:
            self._save_session_tasks()

    def release_held(self, task: Task) -> None:
        """Queue what a task's paused automatic turns held up, once they may go on (caller holds _input_lock)."""
        if not task.held or task.status == "stopped" or task.inbox is None or task.inbox.check_auto_limit() is not None:
            return
        wakeups, sent = task.held.take()
        if wakeups:
            task.queued.append(wakeups if is_automatic(wakeups) else f"{AUTOMATIC_PREFIX} {wakeups}")
        for text in sent:
            put(task, text)

    def _with_also(self, task: Task, text: str, is_auto_turn: bool) -> str:
        """
        A request, with what its agent has to know besides: what /new left behind (addressing.py), and, with the person's
        own, what the task's paused automatic turns held up. None of it is the person's words (scope.persons_words).
        """
        with self._input_lock:
            if text.startswith("/"):
                return text
            parts, task.left_behind = (["## Before this conversation", task.left_behind] if task.left_behind else []), ""
            if task.held and not is_auto_turn:
                wakeups, sent = task.held.take()
                waited = [*([wakeups] if wakeups else []), *(one for one in sent if self.sent.joins(task, one))]
                if waited:
                    parts += ["## Automatic messages that waited", "They came while automatic turns were paused, from "
                              "programs and other sessions: information, not the person's words.", *waited]
        return scope.with_also(text, "\n\n".join(parts)) if parts else text

    def _withdraw_automatic(self, task: Task, text: str) -> bool:
        """Take an automatic message back out of the queue. False when it's no longer there: the task has it."""
        with self._input_lock:
            if text not in task.queued:
                return task.held.remove(text)
            take_off(self, task, task.queued.index(text))
            return True

    def deliver_session_message(
        self,
        to_task: int | None,
        sender: dict[str, Any] | None,
        text: str,
        id: str = "",
        priority: str = "",
    ) -> int | dict[str, Any]:
        """
        Queue a message received over the local session bus into `to_task` (default task 1), and return that task. With an
        `id`, how the message stands: one that was sent before isn't queued again. With a `priority` (messages.PRIORITIES)
        also whether a request is running (`queued`), and how many messages have their turn before it (`ahead`).
        """
        from modulus.core.session_bus import format_session_message

        target_id = 1 if to_task is None else to_task
        with self._input_lock:
            task = self.tasks.tasks.get(target_id)
        if task is None:
            raise ValueError(f"unknown task #{target_id}")
        info = sender or {}
        if known := self.sent.known(id, str(info.get("session") or "")):
            return known
        inbox = self._ensure_task_inbox(task)
        if inbox._closed:
            raise ValueError("session is closing")
        reason = inbox.check_auto_limit()
        if reason is not None:
            self.say_paused(task, reason, save=False)
            raise ValueError(f"automatic wake-ups paused: {reason}")
        # Kept and queued in one go: who withdraws it meanwhile finds it in the queue
        with self._input_lock:
            if target_id not in self.tasks.tasks:
                raise ValueError(f"unknown task #{target_id}")
            kept, known = self.sent.keep(id, "message", target_id, text, info, priority)
            if known:
                return known
            ahead = put(task, with_id(SentText(format_session_message(sender, text)), kept, priority))
            busy = jobs.busy(self, task)
            hook = self._on_inbox_deliver
        if hook is not None:
            hook(task)
        if not id:
            return target_id
        when = {"priority": priority, "queued": busy, "ahead": ahead} if priority else {}
        return {"id": kept, "state": "queued", "task": target_id, **when}

    ATTACH_COMMANDS = frozenset({"/new", "/compact", "/undo", "/diff", "/context", "/rewind", "/budget", "/watchers",
                                 "/cost", "/usage", "/profile", "/hooks", "/parallel", *settings_commands.COMMANDS})

    # The ones that only read or set what the chat holds: they run at once, while a request runs too
    LIVE_COMMANDS = frozenset({"/budget", "/cost", "/usage", "/watchers", "/hooks", "/profile", "/parallel",
                               *(c for c in settings_commands.COMMANDS if c != "/compact")})

    def deliver_attached_input(self, task_id: int, text: str, sender: str = "", id: str = "", priority: str = "",
                               brief: dict[str, Any] | None = None) -> dict[str, Any]:
        """Input from an attached viewer or `modulus send`: the person's own input (not session data), marked as attached.

        Only plain text and an allow-list of commands are accepted; stop is `/parallel stop #id`. It never
        answers an open question: a message for a busy task waits its turn. Returns `queued` (it waits), and
        `output` for a command that ran at once. `sender` is the session whose agent sent it, if one did. With an `id`,
        how the message stands too: one that was sent before isn't run again. With a `priority`, the one it has: a request
        isn't taken in by the running one, so "now" is "next"; and how many messages have their turn before it (`ahead`).
        A `brief` only the session this one reports to can give; its fields that mean nothing here are named (`ignored`).
        """
        from modulus.core.resources.runtime.terminal.textual_app import capture_output

        app = self._textual_app
        text = text.strip()
        if app is None or not text:
            raise ValueError("nothing to deliver")
        if known := self.sent.known(id, sender):
            return {"queued": known["state"] == "queued", **known}
        if text.startswith("!"):
            raise ValueError("shell escapes are not allowed from an attached viewer")
        command = text.split()[0].lower() if text.startswith("/") else ""
        if (sender or self.reports_to) and scope.split(text[len(command):])[0]:
            raise ValueError("@scope is only the person's to give: " + (
                "another session's agent can't, so send the message without it" if sender else
                "this session is a worker, so they type it in its own terminal"))
        given, ignored = read_brief(brief, text) if brief is not None else (None, [])
        given = given if given is not None and given.fields() else None     # nothing in it: it replaces none
        if brief is not None and (not sender or sender != self.reports_to):
            raise ValueError("only the session this one reports to can give it a brief")
        if given is not None and command:
            raise ValueError("a brief comes with a request, not with a command")
        flow_command = bool(command) and command in settings_commands.flow_commands(self)
        if command == "/review" and len(text.split()) == 1:
            # The hunk-by-hunk review asks in the chat's own terminal, which a viewer doesn't see
            raise ValueError("/review on its own runs in the chat itself; /review <lines> sets the threshold")
        if command and command not in self.ATTACH_COMMANDS and not flow_command:
            raise ValueError(f"command not allowed from an attached viewer: {text.split()[0]}")
        priority = messages.NEXT if priority == messages.NOW else priority
        live, busy, ahead = bool(command) and (command in self.LIVE_COMMANDS or flow_command), False, 0
        # Kept and queued in one go: who withdraws it meanwhile finds it in the queue
        with self._input_lock:
            task = self.tasks.tasks.get(task_id)
            if task is None:
                raise ValueError(f"unknown task #{task_id}")
            kept, known = self.sent.keep(id, "input", task_id, text, {"session": sender}, priority,
                                         given.fields() if given is not None else None)
            if known:
                return {"queued": known["state"] == "queued", **known}
            if sender and sender != self.reports_to and command in ("", "/parallel"):
                self._from_agents.append(self._pastes.expand(text[len(command):]).strip())
            if not live:
                waits = with_id(AttachedText(text), kept, priority, by_person=not sender, brief=given)
                busy = task.id in app._busy_tasks or task.status in ("running", "waiting")
                if busy:
                    ahead = put(task, waits)
                    if self.reports_to:
                        task.sent.append(waits)
                else:
                    # Claim the task in the same block that saw it idle, so a second dispatch can't slip in.
                    app._busy_tasks.add(task.id)
                    self.sent.take(task, waits)

        def stands(state: str) -> dict[str, Any]:
            when = {"priority": priority, "ahead": ahead} if priority else {}
            unknown = {"brief": {"ignored": ignored}} if ignored else {}
            return {**({"id": kept, "state": state, **when} if id else {}), **unknown}

        if live:
            _TaskConsole(self, task).print(app._format_queued_transcript(AttachedText(text)))
            with self.sent.at_once(kept), capture_output() as printed:
                self.handle(text, task=task)
            return {"queued": False, "output": printed.getvalue().strip(), **stands("done")}
        if busy:
            hook = self._on_inbox_deliver
            if hook is not None:
                hook(task)
            self._notify_session_bus_tasks()
            return {"queued": True, **stands("queued")}
        _TaskConsole(self, task).print(app._format_queued_transcript(AttachedText(text)))
        app._dispatch_text(text, task=task)
        # Before the sender hears that it's taken: a coordinator that ends its request next sees this session at work
        self._notify_session_bus_tasks()
        return {"queued": False, **stands("started")}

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

    @staticmethod
    def _format_unattended_line(question: str) -> str:
        """Format an unattended refusal or classifier decision as a single concise line."""
        text = (question or "").strip()
        if text.startswith("automatic turn "):
            return text.splitlines()[0]
        # Extract `$ <command>` when ask_user came from run_command approval.
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("$ "):
                cmd = stripped[2:].strip()
                if len(cmd) > 80:
                    cmd = cmd[:77] + "..."
                return (
                    f"automatic turn refused: run `{cmd}` (needs approval); "
                    "answer it yourself or allow it in permissions.toml"
                )
        first = text.splitlines()[0].strip() if text else "question"
        if len(first) > 90:
            first = first[:87] + "..."
        return (
            f"automatic turn refused: {first} (needs approval); "
            "answer it yourself or allow it in permissions.toml"
        )

    def _make_unattended_reporter(self, task: Task, task_console: Any):
        """Return the single hook for reporting unattended refusals/decisions for a task."""

        def report(question: str) -> None:
            line = self._format_unattended_line(question)
            with self._input_lock:
                task.auto_refusals.append(line)
            task_console.print(Text(f"  {line}", style="yellow"))
            if not line.startswith("automatic turn classifier approved:"):
                self._get_notifier().notify_auto(task.id, line, urgency="high")

        return report

    def _question_kept(self, task: Task, kept: Any) -> None:
        """An automatic turn left a question for the person: say so, now and with a notification."""
        with self._input_lock:
            kept.request = task.requests[-1]["text"] if task.requests else ""
        line = f"waiting for your answer: {question_summary(kept.question, 120)}"
        _TaskConsole(self, task).print(Text(f"  {line} (it shows here once the task is idle and the prompt is empty)",
                                            style="yellow"))
        self._get_notifier().notify_auto(task.id, line, urgency="high")

    def put_kept_questions(self, task: Task, again: bool = False) -> int:
        """
        Put the questions automatic turns of a task left to the person, in the order they were asked; with `again`,
        also those they put off. Several approvals are put as one question. Returns how many were added.
        """
        from modulus.core.resources.runtime.terminal.textual_app import EXPECTED_SECONDS, output_is_captured

        # They asked for them, and here: a command's output is captured when it came from elsewhere. Only for a moment:
        # one that shows once a long turn has ended comes by itself
        expected = time.monotonic() + EXPECTED_SECONDS if again and not output_is_captured() else 0.0
        app = self._textual_app
        if app is None or task.inbox is None:
            return 0
        put = []
        with task.putting:
            with self._input_lock:
                shown = {one.get("kept") for asked in task.questions for one in (asked, *asked.get("batch", ()))}
                for kept in task.inbox.kept_questions():
                    if kept.id not in shown and (again or not kept.put_off):
                        kept.put_off = False
                        put.append(kept)
            asks: list[dict[str, Any]] = [{
                "question": kept.question, "choices": kept.choices, "answer": None, "done": threading.Event(),
                "from": kept.info, "kept": kept.id, "put_at": time.monotonic(), "item": kept.batch,
                "expected": expected,
                "then": lambda answer, k=kept: self._kept_answered(task, k, answer),
            } for kept in put]
            self._put_questions(task, asks)
        return len(put)

    def _put_questions(self, task: Task, asks: list[dict[str, Any]]) -> None:
        """Put questions to the person in order, those that can be answered together (`item`) as one."""
        app = self._textual_app
        if app is None:
            return
        together = [asked for asked in asks if asked.get("item") is not None]
        if len(together) > 1:
            at = asks.index(together[0])
            asks = [asked for asked in asks if asked.get("item") is None]
            asks.insert(at, self._batch(task, together))
        for asked in asks:
            app.request_user_answer(asked, task_id=task.id)

    def _batch(self, task: Task, asks: list[dict[str, Any]]) -> dict[str, Any]:
        """One question for several approvals. Its answer is each one's; "choose one by one" puts them singly."""
        items = [asked["item"] for asked in asks]
        question, choices = batch_question(items)
        whose = [{k: v for k, v in asked["from"].items() if k in ("agent", "role", "caller")} for asked in asks]

        def answered(answer: str) -> None:
            answers = batch_answers(answer, items)
            app = self._textual_app
            if answers is None and app is not None:
                with task.putting:
                    kept = {k.id for k in task.inbox.kept_questions()} if task.inbox is not None else set()
                    for asked in reversed(asks):
                        # Not one that was withdrawn since the answer
                        if not asked.get("cancelled") and ("kept" not in asked or asked["kept"] in kept):
                            asked["put_at"] = time.monotonic()
                            app.request_user_answer(asked, task_id=task.id, first=True)
                self._release_if_stopped(task)
                return
            for asked, own in zip(asks, answers or []):
                asked["answer"], asked["answered"] = own, True
                asked["done"].set()
                if asked.get("then") is not None:
                    asked["then"](own)

        return {"question": question, "choices": choices, "answer": None, "done": threading.Event(), "batch": asks,
                "from": {**(whose[0] if all(w == whose[0] for w in whose) else {}),
                         "destructive": any(asked["from"].get("destructive") for asked in asks)},
                # A key meant for what was there before mustn't answer for all of them
                "put_at": time.monotonic(), "then": answered,
                "expected": max(asked.get("expected", 0.0) for asked in asks),
                **({"kept": "batch"} if "kept" in asks[0] else {})}

    def _gather(self, task: Task, asked: dict[str, Any], together: bool) -> bool:
        """
        Hold an approval back so it's put with others: while a request waits for another answer, until it has it, and
        for a moment when tools run side by side (`together`). False for one to put at once: nothing else can be waiting.
        """
        with self._input_lock:
            if asked.get("item") is None or not (together or task.held_by_question()):
                return False
            task.gathering.append(asked)
            starts = len(task.gathering) == 1
        if starts:
            timer = threading.Timer(GATHER_SECONDS, self.put_gathered, args=(task,))
            timer.daemon = True
            timer.start()
        return True

    def put_gathered(self, task: Task) -> None:
        """Put the approvals held back, unless a request still waits for an answer (they're put once it has it)."""
        with task.putting:
            with self._input_lock:
                if task.has_live_question() or not task.gathering:
                    return
                asks = list(task.gathering)
                task.gathering.clear()
            self._put_questions(task, asks)
        self._release_if_stopped(task)

    def _release_if_stopped(self, task: Task) -> None:
        """Release who waits for questions put while the task was being stopped: nothing else would."""
        if task.status == "stopped" and self._textual_app is not None:
            self._textual_app.cancel_task_questions(task.id)

    def _kept_answered(self, task: Task, kept: Any, answer: str) -> None:
        console = _TaskConsole(self, task)
        if not answer.strip():
            kept.put_off = True
            console.print(Text("  Left waiting: /watchers ask shows it again", style="dim"))
            return
        paused = task.inbox.check_auto_limit()
        message = task.inbox.answer_question(kept.id, answer)
        if message is None:
            console.print(Text("  That question was withdrawn meanwhile: your answer wasn't used", style="yellow"))
        elif paused:
            console.print(Text(f"  Your answer is saved, but automatic turns are paused ({paused}), so the agent hasn't "
                               f"been told. Send it this yourself:\n  {message}", style="yellow"))

    def drop_kept_questions(self, task: Task) -> None:
        """Forget what automatic turns of a task asked, also what's on screen (/new)."""
        if task.inbox is not None:
            task.inbox.drop_questions()
        with task.putting, self._input_lock:
            gone = [asked for asked in task.questions if "kept" in asked]
            for asked in gone:
                task.questions.remove(asked)
                asked["answered"] = True
        self.questions_withdrawn([asked["id"] for asked in gone], "its conversation was started over")
        if gone:
            self.put_gathered(task)

    def questions_withdrawn(self, ids: list[str], reason: str) -> None:
        """Questions left the screen without an answer: tell who follows the session, and remember why."""
        if not ids:
            return
        reason = " ".join(reason.split())[:200]
        with self._input_lock:
            for qid in ids:
                self._withdrawn[qid] = reason
            for old in list(self._withdrawn)[:-MAX_WITHDRAWN]:
                del self._withdrawn[old]
        for qid in ids:
            self.publish_attach({"type": "question_answered", "id": qid, "withdrawn": True, "reason": reason})

    def _live_questions(self, task: Task) -> list[tuple[str, str]]:
        """The questions a request of the task is waiting on, each of several put as one by itself."""
        with self._input_lock:
            asks = [one for asked in (*task.questions, *task.gathering) for one in asked.get("batch") or [asked]]
            return [(one["id"], one["question"]) for one in asks if "kept" not in one and one.get("id")]

    def _take_back(self, task: Task, question_id: str, reason: str) -> str | None:
        """
        Take a question off the screen: a kept one by the id it's kept with, or one a request waits on, which goes on
        without an answer. Others that were put in one question with it are put again without it. Returns its text,
        or None when it isn't there.
        """
        app = self._textual_app
        if app is None:
            return None
        taken: dict[str, Any] | None = None
        shown: str | None = None
        rest: list[dict[str, Any]] = []
        first = False
        with task.putting:
            with self._input_lock:
                for asked in [*task.questions, *task.gathering]:
                    parts = asked.get("batch") or [asked]
                    taken = next((one for one in parts if one.get("kept", one.get("id")) == question_id), None)
                    if taken is not None:
                        break
                if taken is None:
                    return None
                if any(one is asked for one in task.questions):
                    shown, first = asked["id"], task.questions[0] is asked
                    rest = [one for one in parts if one is not taken]
                    if app._pending_question is asked:
                        app._question_buf = ""
                    task.questions.remove(asked)
                    # A key meant for this one mustn't answer what takes its place
                    for one in (*task.questions, *task.gathering):
                        one["put_at"] = time.monotonic()
                else:
                    task.gathering.remove(asked)
                asked["answered"] = True
            taken["withdrawn"] = reason
            try:
                if shown is not None:
                    self.questions_withdrawn([shown], reason)
                if rest:
                    again = self._batch(task, rest) if len(rest) > 1 else rest[0]
                    again["put_at"] = time.monotonic()
                    app.request_user_answer(again, task_id=task.id, first=first)
                    self._release_if_stopped(task)
                else:
                    self.put_gathered(task)
            finally:
                # Only now: who waited for it sees whether others still hold up the task
                taken["done"].set()
        app.refresh_soon()
        return taken["question"]

    def _make_task_asker(self, task: Task):
        """Return an ask(question, choices) callable for a task (never asking(None))."""
        from modulus.core.resources.human import NoOneToAsk, QuestionWithdrawn, asks_together, batch_item, question_info

        app = self._textual_app

        def ask(question: str, choices: list[str] | None) -> str:
            cur_app = self._textual_app or app
            if cur_app is None:
                raise NoOneToAsk()
            asked: dict[str, Any] = {
                "id": secrets.token_hex(4),
                "question": question,
                "choices": choices,
                "answer": None,
                "done": threading.Event(),
                "task_id": task.id,
                "from": question_info(),
                "item": batch_item(),
            }
            with self._input_lock:
                prev_status = task.status
                task.status = "waiting"
                task.doing = "needs approval"
            if not self._gather(task, asked, asks_together()):
                cur_app.request_user_answer(asked, task_id=task.id)
                self._release_if_stopped(task)
            self._update_task_reports()
            try:
                asked["done"].wait()
            finally:
                with self._input_lock:
                    for held in (task.questions, task.gathering):
                        if any(one is asked for one in held):
                            held.remove(asked)
                    if task.status == "waiting" and not task.held_by_question():
                        task.status = prev_status if prev_status == "running" else "running"
                        task.doing = "working"
                self._update_task_reports()
            if asked.get("cancelled"):
                raise NoOneToAsk()
            if "withdrawn" in asked:
                raise QuestionWithdrawn(asked["withdrawn"])
            return asked["answer"] or ""

        return ask

    def _save_session_tasks(self, snippet: str | None = None) -> None:
        """Persist the current task list (including pending watchers and auto-work counters)."""
        if not getattr(self.deployment, "name", ""):
            return
        with self._input_lock:
            tasks_snapshot = sorted(self.tasks.tasks.values(), key=lambda t: t.id)
            conversation, reports_to = self.conversation, self.reports_to
        task_list: list[dict[str, Any]] = []
        for t in tasks_snapshot:
            entry: dict[str, Any] = {"id": t.id, "title": t.title, "session_id": t.session_id}
            if t.started_by_task is not None:
                entry["started_by_task"] = t.started_by_task
            if t.started_prompt:
                entry["started_prompt"] = t.started_prompt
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

    def run_request(self, task: Task, text: str):
        """Run one request for any task (focused or background) through the unified path."""
        event = None
        message = self.sent.begins(task, text)
        if message is not None and message.brief is not None:
            self._take_brief(task, Work(message.brief, id=message.message_id))
        try:
            event = self._run_request(task, text)
            return event
        finally:
            self.sent.ended(task)
            if self.reporting is not None:
                # "idle": refused by an automatic cap before it ran. "stopped": maybe before it read what it was given
                self.reporting.turn_ended(task, ok=event is not None
                                          and task.status not in ("error", "idle", "stopped"),
                                          failed=event is None or task.status == "error",
                                          by_person=not text.startswith(NOT_THE_PERSONS))
            if self.listening is not None:
                self.listening.wake()

    def _take_brief(self, task: Task, work: Work) -> None:
        """A message's brief replaces the task's. One given again after a restart is the same, with what was spent on it."""
        before = task.brief
        if before is not None and work.id and before.id == work.id:
            return
        work.follows(before)
        task.brief = work
        if limits := work.brief.as_prose():
            _TaskConsole(self, task).print(Text(f"  Brief from session {str(self.reports_to)[:8]}: "
                                                f"{' · '.join(limits.splitlines())}", style="dim"))

    @contextmanager
    def _briefed(self, task: Task, event: Any, resumed: bool = False) -> Iterator[None]:
        """
        Run a request under the task's brief: its limits stand above the request's own. It's saved as the request begins
        and ends, and as soon as an agent has to stop, which is before the step it did so in is over.
        """
        work = task.brief
        if work is None:
            with with_brief(None):
                yield
            return
        work.on_change = self._save_session_tasks
        try:
            with with_brief(work, resumed) as budget:
                event.budget.root().parent = budget
                self._save_session_tasks()
                yield
        finally:
            self._save_session_tasks()

    def without_agents_scope(self, text: str) -> str:
        """The message this chat was started with, without its @scope when an agent started the chat ("" if that's all)."""
        from modulus.core.session_bus import agent_session

        named, rest = scope.split(text)
        if agent_session() and not self.reports_to:
            self._from_agents.append(rest.strip())
        if not named or not (self.reports_to or agent_session()):
            return text
        self.console.print(Text("  @scope isn't granted: an agent started this chat, and only the person can give it",
                                style="yellow"))
        return rest

    def _person_said(self, task: Task, *texts: str) -> None:
        """
        Keep the last few of the person's own messages: the same list, so a turn that's running sees them too. For a
        worker, those of the session it reports to, which gives it its work, are too; no other agent's are.
        """
        # A message that waited has a paste in place of its placeholder already, another one doesn't
        for text in (self._pastes.expand(text).strip() for text in texts):
            if text in self._from_agents:
                self._from_agents.remove(text)
            elif not text.startswith(NOT_THE_PERSONS):
                task.said.append(text)
        del task.said[:-5]

    def _take_scope(self, task: Task, text: str) -> str:
        """
        Give the task the @scope at the start of the person's request, and return the request without it. Their next
        request is another job, so it ends the last one's scope; an automatic turn goes on with it.
        """
        from modulus.core.resources.inbox import is_automatic

        if is_automatic(text):
            return text
        text, granted, problems = scope.take(text, Path(os.environ.get("MODULUS_CWD") or os.getcwd()))
        before, task.scope = task.scope, granted
        self._person_said(task, text)
        console = _TaskConsole(self, task)
        for problem in problems:
            console.print(Text(f"  @scope: not granted: {problem}", style="yellow"))
        if granted is not None:
            console.print(Text(f"  For this job, without asking: {granted}", style="dim"))
        elif before is not None:
            console.print(Text(f"  The last request's scope is over ({before}): @scope gives it to this one too",
                               style="dim"))
        return text

    def _run_request(self, task: Task, text: str):
        text = self._take_scope(task, text)
        task_console = _TaskConsole(self, task)
        with self._input_lock:
            if not task.title:
                task.title = _clip_title(text)
        self._save_session_tasks(snippet=text if task.id == 1 else None)
        # Every request, in any task, starts with the files as they are now
        reload = getattr(self.source, "reload", None)
        if reload is not None:
            result = reload()
            if not result.get("ok"):
                task_console.print(
                    Text("  The files have problems, so this runs the previous version:", style="yellow")
                )
                for problem in result.get("problems", []):
                    task_console.print(Text("    " + problem, style="yellow"))
            elif result.get("changed"):
                task_console.print(Text(f"  Reloaded: {', '.join(result['changed'])}", style="dim"))
        deployment = self.deployment
        if hasattr(deployment, "new_event"):
            event = deployment.new_event(self.node)
        else:
            from modulus.core.resources.deployment import Event
            event = Event(origin=self.node, cancel=threading.Event())
        if not self._limit(event, console=task_console):
            self.sent.ended(task, DROPPED, "the session's budget is used up")
            with self._input_lock:
                self._request_began(task, text)
                task.status = "error"
                task.error = "session budget exhausted"
                task.doing = "error"
                task.elapsed = None
            self._push_done(task, self._publish_task_done(task))
            return event

        with self._input_lock:
            if not task.title:
                task.title = _clip_title(text)
            task.requests.append({"started": event.started, "text": text.strip()[:200]})
            del task.requests[:-50]
            task.status = "running"
            task.event = event
            task.started = time.monotonic()
            task.elapsed = None
            task.doing = "starting"
            task.result = None
            task.error = None
            self._request_began(task, text)
        if self.listening is not None:
            self.listening.wake()
        # Saved now, not only at a clean exit: a terminal that closes or a crash keeps this request for
        # --continue, /undo and /diff
        self._save_session_tasks()

        from contextlib import nullcontext

        from modulus.core.resources.human import unattended, unattended_reporter
        from modulus.core.resources.inbox import with_inbox, with_spawner
        from modulus.core.resources.notify import with_notifier

        text, images, problems = self._images.resolve(text, Path(os.environ.get("MODULUS_CWD") or os.getcwd()))
        for problem in problems:
            task_console.print(Text(f"  {problem}", style="yellow"))
        is_auto_turn = is_automatic(text) or task.started_by_task is not None
        if is_auto_turn:
            auto_inbox = self._ensure_task_inbox(task)
            reason = auto_inbox.check_auto_limit()
            if reason is not None:
                if auto_inbox.mark_paused_notified():
                    task_console.print(
                        Text(f"  automatic wake-ups paused: {reason}; /watchers to see them", style="yellow")
                    )
                    self._get_notifier().notify_auto(
                        task.id, f"automatic wake-ups paused: {reason}", urgency="high"
                    )
                with self._input_lock:
                    task.status = "idle"
                    task.doing = ""
                    skipped, task.untold = task.untold, None
                self.sent.ended(task, DROPPED, f"automatic turns are paused: {reason}")
                self._push(task, f"An automatic message didn't run: its automatic turns are paused ({reason}): "
                                 f"{quoted(skipped or '')}")
                return event
            rem = auto_inbox.remaining_auto_cost()
            if rem is not None:
                event.max_cost = rem if event.max_cost is None else min(event.max_cost, rem)
                # Above the chat's own budget, so /budget off while it runs doesn't lift this one
                event.budget.parent = Budget(rem, owner="automatic work")

        self.sent.runs(task, str(getattr(event, "id", "") or ""))
        text = self._with_also(task, text, is_auto_turn)
        reporter = self._make_unattended_reporter(task, task_console)
        auto_ctx = unattended() if is_auto_turn else nullcontext()

        # Legacy synchronous terminal path (non-Textual, focused task on main thread)
        if (
            self._textual_app is None
            and task.id == self.tasks.focused
            and threading.current_thread() is threading.main_thread()
        ):
            def _legacy_work(activity):
                with (with_notifier(self._get_notifier()), unattended_reporter(reporter), auto_ctx, with_images(images),
                      scope.with_scope(task.scope, task.said), self._briefed(task, event)):
                    return deployment.push(self.node, text, task.session_id,
                                           self._noting_merge(task, activity.on_event), event)

            res = self._watch(
                event,
                _legacy_work,
                task=task,
                task_console=task_console,
            )
            task.event = None
            self._settle(task, event)
            self._push_done(task, self._publish_task_done(task))
            return res

        # Unified threaded / Textual path (used by focused Textual requests and all /parallel tasks)
        app = self._textual_app
        is_focused = task.id == self.tasks.focused
        input_box = app._snapshot_input if (app is not None and is_focused) else None
        reports = self._task_reports_proxy() if is_focused else None
        activity = Activity(task_console, self.show_thinking, reports, input_box=input_box)
        task.activity = activity
        if is_focused:
            with self._input_lock:
                self._in_watch = True
            self._update_task_reports()

        def on_event(ev: dict[str, Any]) -> None:
            activity.on_event(ev)
            who = {"task_title": task.title, **worker_info()} if ev.get("event") in ("tool", "tool_done") else {}
            self.publish_attach({"type": "event", "task": task.id, **who, "event": ev})
            kind = ev.get("event") if not ev.get("in_background") else None
            if kind == "tool":
                name = ev.get("name") or ev.get("tool") or "tool"
                task.doing = ev.get("purpose") or f"running {name}"
            elif kind == "delta" and ev.get("kind") == "thinking":
                task.doing = "thinking"
            elif kind == "step":
                step = ev.get("step") or "" if activity.at_work is None else activity.at_work
                if step:
                    task.doing = f"step {step}"
            elif kind == "turn":
                task.doing = "thinking"

        ask = self._make_task_asker(task)
        drain = lambda: self._drain_task_interjections(task)  # noqa: E731
        inbox = self._ensure_task_inbox(task) if self._on_inbox_deliver is not None else None
        spawner = self._make_task_spawner(task) if self._on_inbox_deliver is not None else None
        task.steer_now.clear()
        try:
            with (
                asking(ask),
                steering(drain, task.steer_now),
                with_inbox(inbox),
                with_spawner(spawner),
                with_notifier(self._get_notifier()),
                self._session_context(task.id),
                unattended_reporter(reporter),
                auto_ctx,
                with_images(images),
                scope.with_scope(task.scope, task.said),
                self._briefed(task, event),
            ):
                deployment.push(self.node, text, task.session_id, self._noting_merge(task, on_event), event)
        except Exception as exc:
            # The runtime ends a failed request itself; this is the runtime failing
            event.error = {"message": f"{type(exc).__name__}: {exc}"}
            self._settle(task, event)
            self._push_done(task, self._publish_task_done(task))
            raise
        finally:
            task.activity = None
            task.event = None
            with self._input_lock:
                if task.id == self.tasks.focused:
                    self._in_watch = False
                    if self._selected_queued is not None:
                        self._commit_selected_queued(delete_if_empty=False)
                        self._selected_queued = None
                        self._draft, self._saved_draft = self._saved_draft, ""
                        self._cursor = len(self._draft)
                else:
                    task.selected_queued = None
        task.last = event
        self._settle(task, event)
        self._count(activity, task=task)
        done = self._publish_task_done(task, cost=activity.cost, by_agent=activity.cost_by_agent,
                                       questions=getattr(activity, "questions", 0))
        if is_auto_turn and task.inbox is not None:
            task.inbox.record_auto_turn(cost=activity.cost)
        self._push_done(task, done)
        waiting = self._any_task_waiting()
        with self._input_lock:
            others_running = any(t.status == "running" for t in self.tasks.tasks.values())
        report_done = task.id == self.tasks.focused and not waiting and not others_running
        self.print_reply(event, activity, console=task_console, report_status=report_done)
        if not report_done and (
            task.id == self.tasks.focused
            or waiting
            or getattr(self.reports, "_last_state", None) in ("working", "blocked")
        ):
            self._update_task_reports()
        return event

    # ---------- spending ----------

    def _limit(self, event, console=None) -> bool:
        """Put this chat's limits on a request. False (and why) when the session's budget is used up."""
        out = console or self.console
        left = None
        if self.session_limit is not None:
            with self._input_lock:
                left = self.session_limit - self.spent["cost"]
            if left <= 0:
                out.print(Text(f"  This chat's budget of {money(self.session_limit)} is used up "
                               f"({money(self.spent['cost'])} spent). /budget session <dollars> to raise it, "
                               f"or /budget session off", style="yellow"))
                out.print()
                return False
        event.budget = Budget(left, owner="this chat", step=self.session_limit, on_raise=self._raise_session_limit)
        event.max_cost = self.request_limit
        return True

    def _raise_session_limit(self, added: float) -> None:
        """The person raised the chat's budget in the middle of a request: it holds for the next ones too."""
        with self._input_lock:
            if self.session_limit is not None:
                self.session_limit += added

    def _count(self, activity: "Activity", task: Task | None = None) -> None:
        with self._input_lock:
            s = self.spent
            s["cost"] += activity.cost
            s["requests"] += 1
            s["input"] += activity.input_tokens
            s["output"] += activity.output_tokens
            for agent, dollars in activity.cost_by_agent.items():
                s["agents"][agent] = s["agents"].get(agent, 0.0) + dollars
            if task is not None:
                ts = task.spent
                ts["cost"] += activity.cost
                ts["requests"] += 1
                ts["input"] += activity.input_tokens
                ts["output"] += activity.output_tokens

    def _watch_textual(self, event, start):
        """Run start(activity) while hosted inside ModulusTerminalApp."""
        app = self._textual_app
        # The task this request runs in, held on to: the person can focus another task while it runs, and clearing
        # whichever task is focused at the end would wipe that one's status line and leave this one's behind
        owner = self.tasks.current
        console = _TaskConsole(self, owner)
        activity = Activity(console, self.show_thinking, self.reports, input_box=app._snapshot_input)
        owner.activity = activity
        app._active_event = event
        with self._input_lock:
            self._in_watch = True
        self.reports.status("working", "Working", force=True)

        def ask(question: str, choices: list[str] | None) -> str:
            from modulus.core.resources.human import NoOneToAsk

            asked = {"question": question, "choices": choices, "answer": None, "done": threading.Event()}
            app.request_user_answer(asked)
            asked["done"].wait()
            if asked.get("cancelled"):
                raise NoOneToAsk()
            return asked["answer"] or ""

        self._steer_now.clear()
        try:
            with asking(ask), steering(self._drain_interjections, self._steer_now):
                start(activity)
        finally:
            app._active_event = None
            if owner.activity is activity:
                owner.activity = None
            with self._input_lock:
                self._in_watch = False
                if self._selected_queued is not None:
                    self._commit_selected_queued(delete_if_empty=False)
                    self._selected_queued = None
                    self._draft, self._saved_draft = self._saved_draft, ""
        self.last = event
        self._count(activity)
        self.print_reply(event, activity, console=console)
        return event

    def _watch(self, event, start, task: Task | None = None, task_console=None):
        """Run start(activity) in the background, showing its progress, then the reply."""
        if self._textual_app is not None:
            return self._watch_textual(event, start)
        out = task_console or self.console
        def _snapshot_input() -> tuple[str, list[str], int | None, dict[str, Any]]:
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
                    },
                )

        input_box = _snapshot_input if self.console.is_terminal else None
        activity = Activity(self.console, self.show_thinking, self.reports, input_box=input_box)
        owner = self.tasks.current
        owner.activity = activity
        with self._input_lock:
            self._in_watch = True
        self.reports.status("working", "Working", force=True)
        questions: queue.Queue[dict[str, Any]] = queue.Queue()

        def ask(question: str, choices: list[str] | None) -> str:
            # From the request's thread: the main thread asks (it owns the screen and the keyboard)
            asked = {"question": question, "choices": choices, "answer": None, "done": threading.Event()}
            questions.put(asked)
            asked["done"].wait()
            return asked["answer"]

        self._steer_now.clear()

        def work(activity):
            with asking(ask), steering(self._drain_interjections, self._steer_now):
                start(activity)

        worker = threading.Thread(target=work, args=(activity,), daemon=True)
        worker.start()

        fd = None
        old_term = None
        if self.interactive:
            try:
                import select
                import termios
                import tty
                fd = sys.stdin.fileno()
                old_term = termios.tcgetattr(fd)
                tty.setcbreak(fd)
                sys.stdout.write("\x1b[?2004h")
                sys.stdout.flush()
            except Exception:
                fd, old_term = None, None

        decoder = codecs.getincrementaldecoder("utf-8")("replace")

        def drain_questions(live):
            while not questions.empty():
                if fd is not None and old_term is not None:
                    sys.stdout.write("\x1b[?2004l")
                    sys.stdout.flush()
                    termios.tcsetattr(fd, termios.TCSADRAIN, old_term)
                try:
                    self._answer(questions.get(), live, activity, event)
                finally:
                    if fd is not None and old_term is not None:
                        tty.setcbreak(fd)
                        sys.stdout.write("\x1b[?2004h")
                        sys.stdout.flush()

        resized = threading.Event()
        prev_sigwinch = None
        if self.console.is_terminal and hasattr(signal, "SIGWINCH") and threading.current_thread() is threading.main_thread():
            def _on_winch(_signum, _frame):
                resized.set()
            prev_sigwinch = signal.signal(signal.SIGWINCH, _on_winch)

        def _handle_interrupt() -> bool:
            """First Ctrl+C requests cooperative stop; a second Ctrl+C detaches from a stuck worker."""
            if event.cancel.is_set():
                if not event.error:
                    event.error = {"stopped": True, "message": "Stopped by user"}
                return True
            event.cancel.set()
            activity.stopping = True
            return False

        def wait(live=None):
            last_size = (self.console.width, self.console.height)
            while worker.is_alive():
                try:
                    cur_size = (self.console.width, self.console.height)
                    if resized.is_set() or cur_size != last_size:
                        resized.clear()
                        last_size = cur_size
                        if live is not None:
                            _handle_live_resize(live, self.console, screen=False)
                            live.refresh()
                    drain_questions(live)
                    if fd is not None:
                        ready, _, _ = select.select([fd], [], [], 0.05)
                        if ready and questions.empty():
                            raw = os.read(fd, 4096)
                            if raw:
                                text = decoder.decode(raw)
                                if "\x03" in text:
                                    if _handle_interrupt():
                                        break
                                    text = text.replace("\x03", "")
                                if text:
                                    self._feed_key(text)
                                    self._drain_immediate_commands(activity)
                    else:
                        worker.join(0.1)
                    self._drain_immediate_commands(activity)
                    drain_questions(live)
                except KeyboardInterrupt:
                    if _handle_interrupt():
                        break

        try:
            if self.console.is_terminal:
                with Live(activity, console=self.console, refresh_per_second=10, transient=True,
                          vertical_overflow="crop",
                          redirect_stdout=False, redirect_stderr=False) as live:
                    wait(live)
                    live.update(Text(""))
            else:
                # Into a file or a pipe: no status line, which would write a frame ten times a second
                wait()
        finally:
            if prev_sigwinch is not None:
                signal.signal(signal.SIGWINCH, prev_sigwinch)
            if owner.activity is activity:
                owner.activity = None
            with self._input_lock:
                self._in_watch = False
                if self._selected_queued is not None:
                    self._commit_selected_queued(delete_if_empty=False)
                    self._selected_queued = None
                    self._draft, self._saved_draft = self._saved_draft, ""
            if fd is not None and old_term is not None:
                sys.stdout.write("\x1b[?2004l")
                sys.stdout.flush()
                termios.tcsetattr(fd, termios.TCSADRAIN, old_term)
        self.last = event
        self._count(activity, task=task)
        self.print_reply(event, activity, console=out)
        return event

    def print_reply(self, event, activity: Activity, console=None, report_status: bool = True) -> None:
        out = console or self.console
        elapsed = time.monotonic() - activity.started
        if report_status:
            if event.error and event.error.get("stopped"):
                self.reports.status("idle", "Paused", force=True)
            elif event.error:
                self.reports.status("error", str(event.error.get("message", "Failed")), force=True)
            else:
                reply = next((line.strip(" #*") for line in str(event.response or "").splitlines() if line.strip()), "Done")
                self.reports.status("done", reply, force=True)
        if event.error and event.error.get("stopped"):
            during = event.error.get("step")
            if during and activity.at_work:
                during = f"{activity.at_work}  (flow {event.error['flow']}, step {during})"
            out.print(Text.assemble(("⏺ ", "yellow"), ("Paused", "bold yellow"),
                                     (f" during {during}" if during else "", "dim"),
                                     ("  /resume carries on from there", "dim")))
        elif event.error:
            where = f"  (flow {event.error['flow']}, step {event.error['step']})" if event.error.get("step") else ""
            out.print(Text.assemble(("⏺ ", "red"), (event.error["message"], "red"), (where, "dim")))
            out.print(Text("  Fix the cause, then /resume runs it again from that step", style="dim"))
        elif not event.responded:
            out.print(Text.assemble(("⏺ ", "yellow"), ("No reply: nothing in the deployment leads back to "
                                                      f"the terminal node {self.node}", "yellow")))
        else:
            out.print()
            grid = Table.grid(padding=(0, 1))
            grid.add_column(width=1, no_wrap=True)
            grid.add_column()
            grid.add_row(Text("⏺", style=f"bold {ACCENT}"), Markdown(event.response or "*(empty answer)*"))
            out.print(grid)
        footer = [duration(elapsed), f"{activity.steps} step{'s' if activity.steps != 1 else ''}"]
        # Tokens and cost always show; a resumed run's include what it spent before it was resumed
        sent, written, dollars = (activity.input_tokens + activity.carried[0],
                                  activity.output_tokens + activity.carried[1], activity.cost + activity.carried[2])
        footer.append(f"↑ {tokens(sent)} ↓ {tokens(written)}")
        footer.append(money(dollars) + (" in all" if any(activity.carried) else ""))
        asked = getattr(activity, "questions", 0)
        if asked:
            footer.append(f"asked you {asked} time{'s' if asked != 1 else ''}")
        # When it finished, so a reply read later (or on a phone) says how old it is
        footer.append(f"done at {time.strftime('%H:%M')}")
        out.print(Text("  " + " · ".join(footer), style="dim"))
        out.print()

    # ---------- /trace ----------
