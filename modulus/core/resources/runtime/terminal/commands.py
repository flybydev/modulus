# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from rich.padding import Padding
from rich.rule import Rule
from rich.text import Text

from modulus.core import settings
from modulus.core.models.flow import clean_title
from modulus.core.resources.agent.budget import NO_LIMIT
from modulus.core.resources.llm.prices import money
from modulus.core.resources.memory import NotesMemory
from modulus.core.resources.runtime.terminal import settings_commands
from modulus.core.resources.runtime.terminal.formatting import (
    ACCENT,
    HELP,
    _safe_profile_value,
    clip,
    duration,
    short_args,
    tokens,
)
from modulus.core.resources.runtime.terminal.host import ChatHost
from modulus.core.resources.runtime.terminal.sent import put
from modulus.core.scope import with_scope


class CommandsMixin(ChatHost):
    def _active_task(self, task: Any = None) -> Any:
        if task is not None:
            return task
        tasks = getattr(self, "tasks", None)
        return tasks.current if tasks is not None else None

    def _task_console(self, task: Any = None) -> Any:
        target = self._active_task(task)
        if target is not None and getattr(self, "_textual_app", None) is not None:
            from modulus.core.resources.runtime.terminal.task import _TaskConsole
            return _TaskConsole(self, target)
        return self.console

    # Set by /restart: the command line that starts this chat again once it has closed (see restart_argv)
    restart_argv: list[str] | None = None
    # Set by /update: upgrade Modulus (as `modulus update` does) before starting again
    update_first = False

    def handle(self, text: str, task: Any = None) -> bool:
        """Run a message or a /command. Returns False to quit."""
        with self.sent.command(self._active_task(task), text):
            return self._handle(text, task)

    def _handle(self, text: str, task: Any) -> bool:
        if not text:
            return True
        target = self._active_task(task)
        if target is not None:
            self._message_started(target, text)
        if text.startswith("!"):
            self.run_shell(text[1:].strip(), task=target)
            self._task_console(target).print()
            return True
        if text.startswith("/"):
            command = text.split()[0].lower()
            if command in ("/quit", "/exit", "/q"):
                return False
            if command in ("/restart", "/update"):
                busy = [t.id for t in self.tasks.tasks.values() if t.activity is not None]
                if busy:
                    self.console.print(Text(f"  Task {', '.join(f'#{n}' for n in busy)} is running: {command} once "
                                            "it's done, or stop it first", style="yellow"))
                    return True
                from modulus.core import merge_queue
                if merging := merge_queue.going_line(merge_queue.going()):
                    self.console.print(Text(f"  {merging}: {command} once that has ended, since it wouldn't go on",
                                            style="yellow"))
                    return True
                # The profile in use now (/profile may have changed it), when the source has profiles
                self.restart_argv = restart_argv(self.session_id, profile=getattr(self.source, "profile", KEEP))
                self.update_first = command == "/update"
                self.console.print(Text("  Updating Modulus, then restarting with this conversation..."
                                        if self.update_first else "  Restarting, keeping this conversation...",
                                        style="dim"))
                return False
            if command == "/help":
                for name, what in [*HELP, *settings_commands.help_rows(self)]:
                    self.console.print(Text.assemble((f"  {name:<10} ", "bold"), (what, "dim")))
            elif command == "/new":
                from modulus.core.sessions import record_session
                new_sid = secrets.token_hex(6)
                out = self._task_console(target)
                # Cancel watchers and reset auto limits BEFORE mutating session_id so the old
                # session keeps its original task session_id and clears its persisted watchers.
                if target is None or target.id == 1:
                    tasks_to_clear = list(self.tasks.tasks.values())
                else:
                    tasks_to_clear = [target]
                for t in tasks_to_clear:
                    t.last_done = t.scope = None
                    t.said = []
                    if t.inbox is not None:
                        t.inbox.cancel_all()
                        t.inbox.reset_auto_limits()
                        self.drop_kept_questions(t)
                    with self._input_lock:
                        # The wake-ups go with their watchers, messages from other sessions go along
                        for one in t.held.take()[1]:
                            put(t, one)
                if target is not None:
                    target.session_id = new_sid
                if target is None or target.id == 1:
                    with self._input_lock:
                        self.sent.move(self.session_id, new_sid)
                        self.session_id = new_sid
                    ws = os.environ.get("MODULUS_CWD") or os.getcwd()
                    # A worker's new conversation still reports to the session that started it
                    record_session(self.deployment.name, ws, self.session_id, reports_to=self.reports_to)
                    self._announce_restart(again=True)
                    app = getattr(self, "_textual_app", None)
                    if app is not None and hasattr(app, "_restart_session_bus"):
                        app._restart_session_bus()
                    out.print(Text("  New conversation", style="dim"))
                else:
                    out.print(Text(f"  New conversation for task #{target.id}", style="dim"))
            elif command == "/review" and len(text.split()) == 1 and self._hook("revert") is not None:
                self.review_hunks(task=target)
            elif settings_commands.handles(self, command) and (command != "/compact" or len(text.split()) > 1):
                settings_commands.run(self, command, text.split()[1:])
            elif command == "/compact":
                self.compact(task=target)
            elif command == "/sessions":
                self.sessions_command(text.split()[1:])
            elif command == "/memory":
                self.memory_command(text.split()[1:])
            elif command == "/thinking":
                self.show_thinking = not self.show_thinking
                self.console.print(Text(f"  Thinking is {'shown in full' if self.show_thinking else 'summarised'}", style="dim"))
            elif command == "/trace":
                self.print_trace(task=target)
            elif command == "/budget":
                self.budget_command(text.split()[1:])
            elif command == "/cost":
                self.print_cost()
            elif command == "/usage":
                from modulus.core.resources.runtime.terminal.usage import print_usage
                print_usage(self, target)
                return True
            elif command == "/profile":
                self.profile_command(text.split()[1:], task=target)
            elif command == "/rename":
                self.rename_command(text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else "", task=target)
            elif command == "/runs":
                if text.split()[1:2] == ["delete"]:
                    self.delete_runs(text.split()[2:])
                else:
                    self.print_runs()
            elif command == "/rewind":
                self.rewind_picker(task=target)
            elif command == "/undo":
                self.undo(task=target)
            elif command == "/diff":
                self.show_diff(task=target)
            elif command == "/pr":
                self.open_pr(task=target)
            elif command == "/context":
                self.show_context(task=target)
            elif command == "/image":
                from modulus.core.resources import attachments
                out = self._task_console(target)
                arg = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
                try:
                    if arg:
                        path = attachments.image_path(arg, Path(os.environ.get("MODULUS_CWD") or os.getcwd()))
                        if path is None:
                            raise attachments.ImageError(f"{arg} is not an image file")
                        placeholder = self._images.hold(attachments.load_image(path))
                    else:
                        placeholder = self._images.hold(attachments.clipboard_image())
                    out.print(Text(f"  {placeholder} will go with your next message", style="dim"))
                except attachments.ImageError as e:
                    out.print(Text(f"  [modulus] {e}", style="yellow"))
            elif command == "/resume":
                self.resume(text.split()[1] if len(text.split()) > 1 else None, task=target)
                return True
            elif command == "/parallel":
                arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
                self.parallel_command(arg)
            elif command == "/watchers":
                arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
                self.watchers_command(arg)
            elif command == "/hooks":
                self.hooks_command()
            elif command == "/task":
                arg = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
                parts = arg.split(None, 1) if arg else []
                if parts and parts[0].lower() == "new":
                    title = parts[1].strip() if len(parts) > 1 else "new task"
                    new_task = self.tasks.new(title)
                    new_task.status = "idle"
                    self._save_session_tasks()
                    app = getattr(self, "_textual_app", None)
                    if app is not None:
                        app.focus_task(new_task.id)
                    else:
                        self.tasks.focus(new_task.id)
                    self._task_console(new_task).print(Text(f"  Created task #{new_task.id}: {new_task.title}", style="dim"))
                elif arg.lstrip("#").isdigit():
                    tid = int(arg.lstrip("#"))
                    app = getattr(self, "_textual_app", None)
                    ok = app.focus_task(tid) if app is not None else self.tasks.focus(tid)
                    if not ok:
                        self.console.print(Text(f"  No task #{tid}", style="yellow"))
                else:
                    self.console.print(Text("  Usage: /task <number> | /task new [title]", style="yellow"))
            elif command == "/dashboard":
                self.dashboard_command()
            elif command == "/btw":
                arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
                self.btw_command(arg)
            else:
                self.console.print(Text(f"  Unknown command {command}: /help lists them", style="yellow"))
            self.console.print()
            return True
        if task is not None:
            self.run_request(task, text)
        else:
            self.send(text)
        return True

    def session_settings(self) -> dict[str, Any]:
        """
        What was changed for this chat, as JSON values, for the chat a /restart starts: /set, /effort and the like,
        /thinking, what was allowed for the session, and /budget with what was spent, so a session budget doesn't start over.
        """
        from modulus.core import session_grants
        return {"settings": settings.snapshot(), "show_thinking": self.show_thinking, "spent": self.spent,
                "request_limit": self.request_limit, "session_limit": self.session_limit,
                "allowed": session_grants.snapshot()}

    def restore_session_settings(self, saved: dict[str, Any]) -> None:
        """Carry on with the chat's own part of `session_settings` (the rest is restored before the flow is built)."""
        from modulus.core import session_grants
        session_grants.restore(saved.get("allowed"))
        self.show_thinking = saved.get("show_thinking", self.show_thinking)
        self.spent.update(saved.get("spent") or {})
        self.request_limit = saved.get("request_limit")
        self.session_limit = saved.get("session_limit")

    def dashboard_command(self) -> None:
        """Open the fullscreen TUI dashboard showing machine stats, models/costs, and tasks/agents."""
        from modulus.core.resources.runtime.dashboard import run_dashboard
        run_dashboard(self)

    def _sent_by_program(self) -> bool:
        """Whether the command came over the session bus: it answers with text, since no one there sees a menu."""
        if getattr(self, "_textual_app", None) is None:
            return False
        from modulus.core.resources.runtime.terminal.textual_app import output_is_captured
        return output_is_captured()

    def profile_command(self, args: list[str], task: Any = None) -> None:
        """List [profile.<name>] tables from modulus.toml, or switch to one mid-session."""
        set_profile = getattr(self.source, "set_profile", None)
        if set_profile is None:
            self.console.print(Text("  This deployment can't switch profiles while running", style="dim"))
            return
        if not args:
            active = getattr(self.source, "profile", None)
            try:
                profiles = self.source.profiles() if hasattr(self.source, "profiles") else {}
            except ValueError as e:
                self.console.print(Text(f"  {e}", style="yellow"))
                return
            if not profiles:
                self.console.print(Text("  No [profile.<name>] tables are defined in modulus.toml", style="dim"))
                return
            label = active if active is not None else "default"
            self.console.print(Text(f"  Active profile: {label}", style="dim"))
            if not self.interactive or self._in_watch or self._sent_by_program():
                for name in sorted(profiles):
                    marker = "* " if name == active else "  "
                    summary = ", ".join(f"{k}={_safe_profile_value(k, v)}" for k, v in profiles[name].items())
                    self.console.print(Text.assemble(("  " + marker + name, "bold" if name == active else ""),
                                                     ("  " + summary, "dim")))
                return
            options: list[tuple[str | None, str]] = [
                (None, "default ([vars] in modulus.toml)" + (" (active)" if active is None else "")),
            ]
            for name in sorted(profiles):
                summary = ", ".join(f"{k}={_safe_profile_value(k, v)}" for k, v in profiles[name].items())
                tag = " (active)" if name == active else ""
                options.append((name, f"{name}{tag}" + (f"  {summary}" if summary else "")))
            labels = [opt[1] for opt in options]
            was = task.status if task is not None else None
            picked = self._pick(task, "Switch to which profile?", labels)
            if task is not None and was not in ("running", "waiting"):
                # Asking marked the task as running: that's this command, not a request the switch would disturb
                with self._input_lock:
                    task.status = was
            if picked is None or picked not in labels:
                return
            target = options[labels.index(picked)][0]
        else:
            target = None if args[0].lower() in ("default", "none", "off", "reset") else args[0]
        tasks_mgr = getattr(self, "tasks", None)
        if tasks_mgr is not None:
            with self._input_lock:
                running = [t.id for t in tasks_mgr.tasks.values() if t.status in ("running", "waiting")]
            if running:
                self.console.print(Text(
                    "  Cannot switch profiles while a task is running; wait for running tasks to finish or stop them first.",
                    style="yellow",
                ))
                return
        result = set_profile(target)
        if result.get("ok"):
            if target is None:
                self.console.print(Text("  Switched to default profile ([vars] in modulus.toml)", style="dim"))
            else:
                self.console.print(Text(f"  Switched to profile '{target}'", style="dim"))
            return
        for problem in result.get("problems", ["couldn't switch profile"]):
            self.console.print(Text(f"  {problem}", style="yellow"))

    def show_context(self, task: Any = None) -> None:
        """/context: roughly what fills each agent's context (system prompt, tool definitions, conversation)."""
        from modulus.core.resources.runtime.terminal.formatting import tokens

        target = self._active_task(task)
        out = self._task_console(target)
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        agents: dict[str, Any] = {}
        for flow in (getattr(self.deployment, "flows", None) or {}).values():
            for name, agent in (getattr(flow, "agents", None) or {}).items():
                agents.setdefault(name, agent)
        rows = []
        for name, agent in agents.items():
            try:
                rows.append((name, agent.context_report(sid)))
            except Exception:
                continue
        if not rows:
            out.print(Text("  No agents to report on", style="dim"))
            return
        from rich.padding import Padding
        from rich.table import Table

        # A grid, so a line too long for the terminal wraps under its own column instead of at the left edge
        out.print(Padding(Text("What each agent's requests start with (estimated, about 4 characters a token):",
                               style="dim"), (0, 0, 0, 2)))
        grid = Table.grid(padding=(0, 2))
        grid.add_column(no_wrap=True)
        grid.add_column()
        for name, r in sorted(rows, key=lambda nr: -(nr[1]["system"] + nr[1]["tools"] + nr[1]["history"])):
            deferred = f", {r['deferred']} more on demand" if r.get("deferred") else ""
            line = (f"system {tokens(r['system'])} · tools {tokens(r['tools'])} "
                    f"({r['tool_count']} tools{deferred}) · conversation {tokens(r['history'])}")
            if r.get("compact_at"):
                line += f" · compacts at {tokens(r['compact_at'])}"
            grid.add_row(name, Text(line))
        out.print(Padding(grid, (0, 0, 0, 2)))
        out.print(Padding(Text("Every model call sends all of it again, with the request's work so far: /cost shows "
                               "what that came to", style="dim"), (0, 0, 0, 2)))

    def _changes_hook(self) -> Any:
        """The terminal node's `diff` function (what a request changed), or None when the deployment has none."""
        return self._hook("diff")

    def _hook(self, name: str) -> Any:
        """A function the terminal node names (`diff`, `revert`, ...), or None when it names none."""
        node = self.deployment.config.nodes.get(self.node)
        hook = node.params.get(name) if node is not None else None
        if not hook:
            return None
        from modulus.core.build import load_function
        return load_function(str(hook))

    def _pick(self, task: Any, question: str, choices: list[str]) -> str | None:
        """
        One of `choices`, for a command that asks: in the full-screen chat as a question card (Textual owns the
        terminal, so the arrow-key menu can't read it), else with the arrow-key menu. None when it's cancelled.
        """
        if getattr(self, "_textual_app", None) is not None and task is not None:
            from modulus.core.resources.human import NoOneToAsk
            try:
                answer = self._make_task_asker(task)(question, choices)
            except NoOneToAsk:
                return None
            return answer if answer in choices else None
        self._task_console(task).print(Text(f"  {question}", style="bold"))
        try:
            return self._choose(choices, allow_other=False)
        except KeyboardInterrupt:
            return None

    def review_hunks(self, task: Any = None) -> None:
        """
        /review: what the last request changed, one hunk at a time, keeping or taking back each. The ones taken
        back go to the terminal node's `revert` function, which puts them back in the files.
        """
        from modulus.core import hunks
        from modulus.core.resources.runtime.terminal.formatting import DONE, diff_lines
        from modulus.core.session_bus import with_session_context

        target = self._active_task(task)
        out = self._task_console(target)
        requests = target.requests if target is not None else []
        diff_fn, revert_fn = self._changes_hook(), self._hook("revert")
        if not requests or diff_fn is None or revert_fn is None:
            out.print(Text("  Nothing to review yet" if not requests else "  This deployment can't review changes",
                           style="dim"))
            return
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        context = (self.session_id, target.id if target is not None else 1,
                   os.environ.get("MODULUS_CWD") or os.getcwd())
        with with_session_context(*context):
            files = hunks.parse(str(diff_fn(float(requests[-1]["started"]), sid) or ""))
        total = sum(len(f.hunks) for f in files)
        if not total:
            out.print(Text("  The last request changed no files that are still changed", style="dim"))
            return
        width = max(20, self.console.width - 4)
        choices = ["keep", "take back", "keep the rest", "take back the rest"]
        undo: list[hunks.FileDiff] = []
        rest: str | None = None
        n = 0
        try:
            for f in files:
                chosen = hunks.FileDiff(f.old_path, f.new_path)
                for hunk in f.hunks:
                    n += 1
                    if rest is None:
                        rows, added, removed = diff_lines(hunks.patch([hunks.FileDiff(f.old_path, f.new_path,
                                                                                      [hunk])]), width)
                        out.print(Text.assemble(("⏺ ", "bold"), (f.path, "bold"), f"  hunk {n} of {total}  ",
                                                (f"+{added}", f"bold {DONE}"), " ", (f"-{removed}", "bold red")))
                        for row in rows:
                            out.print(Padding(row, (0, 0, 0, 2)))
                        picked = self._pick(target, f"Hunk {n} of {total} in {f.path}:", choices)
                        if picked is None:
                            raise KeyboardInterrupt
                        if picked.endswith("the rest"):
                            rest = picked
                        take = picked.startswith("take back")
                    else:
                        take = rest.startswith("take back")
                    if take:
                        chosen.hunks.append(hunk)
                undo.append(chosen)
        except KeyboardInterrupt:
            out.print(Text("  Review stopped: nothing was taken back", style="dim"))
            return
        if not any(f.hunks for f in undo):
            out.print(Text(f"  Kept all {total} hunks", style="dim"))
            return
        with with_session_context(*context):
            said = str(revert_fn(hunks.patch(undo)) or "")
        out.print(Text("  " + said.replace("\n", "\n  "), style="dim"))

    def show_diff(self, task: Any = None) -> None:
        """/diff: what the focused task's last request changed, file by file, as the chat shows a tool's edits."""
        from modulus.core.resources.runtime.terminal.formatting import DONE, diff_lines
        from modulus.core.session_bus import with_session_context

        target = self._active_task(task)
        out = self._task_console(target)
        requests = target.requests if target is not None else []
        if not requests:
            out.print(Text("  No request yet", style="dim"))
            return
        fn = self._changes_hook()
        if fn is None:
            out.print(Text("  This deployment can't show what a request changed", style="yellow"))
            return
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        since = float(requests[-1]["started"])
        try:
            with with_session_context(self.session_id, target.id if target is not None else 1,
                                      os.environ.get("MODULUS_CWD") or os.getcwd()):
                shown = str(fn(since, sid) or "")
        except Exception as e:
            out.print(Text(f"  Couldn't show the changes: {e}", style="yellow"))
            return
        chunks = [c for c in re.split(r"(?m)^(?=--- )", shown) if c.strip()]
        if not any(c.startswith("--- ") for c in chunks):
            out.print(Text("  " + shown.strip(), style="dim"))
            return
        width = max(20, self.console.width - 4)
        for chunk in chunks:
            if not chunk.startswith("--- "):
                out.print(Text("  " + chunk.strip(), style="dim"))
                continue
            lines = chunk.splitlines()
            name = next((line[6:] for line in lines[:2] if line.startswith("+++ b/")), "") or \
                next((line[6:] for line in lines[:1] if line.startswith("--- a/")), "")
            rows, added, removed = diff_lines(chunk, width)
            header = Text.assemble(("⏺ ", "bold"), (name, "bold"), "  ", (f"+{added}", f"bold {DONE}"), " ",
                                   (f"-{removed}", "bold red"))
            out.print(header)
            for row in rows:
                out.print(Padding(row, (0, 0, 0, 2)))

    def open_pr(self, task: Any = None) -> None:
        """/pr: push the branch the focused task's work is on, and open its pull request or update the open one."""
        from modulus.core import github_pr

        target = self._active_task(task)
        out = self._task_console(target)
        if not self.interactive and getattr(self, "_textual_app", None) is None:
            out.print(Text("  /pr asks before it pushes, and there's no one to ask here", style="yellow"))
            return
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        cwd = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
        store = getattr(self.deployment, "run_store", None)
        run = github_pr.quiet_runner
        try:
            work = github_pr.chat_work(store.list() if store is not None else [], sid, cwd, runner=run)
            plan = github_pr.plan_pr(work, cwd, runner=run)
            uncommitted = len(github_pr.git_status_porcelain(cwd, runner=run).splitlines())
            out.print(Text(f"  {plan.branch} ({work.where})"))
            for line in plan.commits[:10]:
                out.print(Text(f"    {line}", style="dim"))
            if len(plan.commits) > 10:
                out.print(Text(f"    and {len(plan.commits) - 10} more commits", style="dim"))
            if uncommitted:
                out.print(Text(f"  {uncommitted} uncommitted file(s) in your working tree won't be in it", style="yellow"))
            if plan.open_pr is None:
                out.print(Text(f"  Title: {plan.title}"))
                shown, then = plan.body, f"open a pull request into {plan.base}"
            else:
                shown, then = plan.block, f"update pull request #{plan.open_pr['number']}"
            for line in shown.splitlines():
                if line.strip() and not line.startswith("<!--"):
                    out.print(Text(f"    {line}", style="dim"))
            where = plan.target.remote if plan.target.branch == plan.branch else \
                f"{plan.target.remote}/{plan.target.branch}"
            was = target.status if target is not None else None
            answer = self._pick(target, f"Push {plan.branch} to {where} and {then}?", ["yes", "no"])
            if target is not None and was not in ("running", "waiting"):
                # Asking marked the task as running, which would leave it so (see profile_command)
                with self._input_lock:
                    target.status = was
            if answer != "yes":
                out.print(Text("  Nothing was pushed", style="dim"))
                return
            out.print(Text("  Pushing...", style="dim"))
            out.print(Text("  " + github_pr.submit_pr(plan, cwd, confirmed=True, runner=run)))
        except github_pr.PRError as e:
            out.print(Text("  " + str(e).replace("\n", "\n  "), style="yellow"))

    def undo(self, task: Any = None) -> None:
        """Take back the last request: its turns leave the memories and its file changes are put back."""
        target = self._active_task(task)
        requests = target.requests if target is not None else []
        if not requests:
            last = target.last if target is not None else self.last
            if last is None and (target is None or target.id == 1):
                last = self.last
            if last is None:
                self._task_console(target).print(Text("  Nothing to undo yet", style="dim"))
                return
            requests.append({"started": last.started, "text": "", "at": last.started})
        self.rewind(target, len(requests) - 1, "both")

    def rewind(self, task: Any, request_index: int, mode: str = "both") -> None:
        """
        Go back to before the request at `request_index` of the task's list (and every later one).
        mode is "both", "conversation" (agents forget the requests) or "code" (the terminal node's
        `undo` function puts changed files back).
        """
        target = self._active_task(task)
        out = self._task_console(target)
        requests = target.requests if target is not None else []
        if not 0 <= request_index < len(requests):
            out.print(Text("  Nothing to rewind to", style="dim"))
            return
        sid = getattr(target, "session_id", None) or getattr(self, "session_id", None)
        deployment = self.deployment
        since = float(requests[request_index]["started"])
        if mode in ("both", "code"):
            node = deployment.config.nodes.get(self.node)
            hook = node.params.get("undo") if node is not None else None
            if hook:
                from modulus.core.build import load_function
                from modulus.core.session_bus import with_session_context
                try:
                    fn = load_function(str(hook))
                    import inspect
                    takes_session = len(inspect.signature(fn).parameters) >= 2
                    # The hook finds this task's snapshots by the session and task the request ran under
                    with with_session_context(self.session_id, target.id if target is not None else 1,
                                              os.environ.get("MODULUS_CWD") or os.getcwd()):
                        said = fn(since, sid) if takes_session else fn(since)
                    if said:
                        out.print(Text("  " + str(said).replace("\n", "\n  ")))
                except Exception as e:
                    out.print(Text(f"  Files weren't put back: {e}", style="yellow"))
            elif mode == "code":
                out.print(Text("  This deployment can't put files back", style="yellow"))
            if mode == "code":
                # The files are back but the requests stay listed; remember it so a later "both" isn't confusing
                for r in requests[request_index:]:
                    r["code_rewound"] = True
                self._save_session_tasks()
                return
        if mode in ("both", "conversation"):
            forgotten = 0
            seen = set()
            for memories in deployment.memories.values():
                for memory in memories.values():
                    if id(memory) not in seen and hasattr(memory, "forget_since"):
                        seen.add(id(memory))
                        forgotten += memory.forget_since(sid, since)
            n = len(requests) - request_index
            if mode == "conversation":
                pass
            elif all(r.get("code_rewound") for r in requests[request_index:]):
                out.print(Text("  The files of these requests were already put back", style="dim"))
            what = "the last request" if n == 1 else f"{n} requests"
            out.print(Text(f"  Forgot {what} ({forgotten} saved turn{'s' if forgotten != 1 else ''})", style="dim"))
            del requests[request_index:]
            if target is not None:
                target.last = None
                target.said = []    # what they took back asks for nothing any more
            if target is None or target.id == 1:
                self.last = None
            self._save_session_tasks()

    def rewind_picker(self, task: Any = None) -> None:
        """/rewind: choose an earlier request, then what to take back."""
        target = self._active_task(task)
        out = self._task_console(target)
        requests = target.requests if target is not None else []
        if not requests:
            out.print(Text("  Nothing to rewind yet", style="dim"))
            return
        labels = []
        for number, r in zip(range(len(requests), 0, -1), reversed(requests)):
            first = (r.get("text") or "").strip().splitlines()[0:1]
            when = time.strftime("%H:%M:%S", time.localtime(float(r["started"])))
            # The number keeps two requests with the same text apart
            labels.append(f"{number}. {when}  {(first[0] if first else '(request)')[:70]}")
        modes = {"both": "both", "conversation only": "conversation", "code only": "code"}
        picked = self._pick(target, "Rewind to before which request?", labels)
        mode = self._pick(target, "Rewind what?", list(modes)) if picked is not None else None
        if picked is None or mode not in modes:
            out.print(Text("  Rewind cancelled", style="dim"))
            return
        picked_index = labels.index(picked)
        self.rewind(target, len(requests) - 1 - picked_index, modes[mode])

    def run_shell(self, command: str, timeout: float = 120.0, task: Any = None) -> None:
        """Run a shell command directly in the workspace without a model turn (!command)."""
        import signal
        import subprocess
        out = self._task_console(task)
        if not command:
            out.print(Text("  Usage: !command (runs a shell command directly in this folder)", style="dim"))
            return
        cwd = os.environ.get("MODULUS_CWD") or os.getcwd()
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        timed_out = threading.Event()

        def _kill_group():
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        def _on_timeout():
            timed_out.set()
            _kill_group()

        timer = threading.Timer(timeout, _on_timeout)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                out.print(Text("  " + raw.rstrip("\r\n")))
            proc.wait()
        except KeyboardInterrupt:
            _kill_group()
            out.print(Text("  Stopped", style="yellow"))
            return
        finally:
            timer.cancel()
            if proc.stdout is not None:
                proc.stdout.close()
        if timed_out.is_set():
            out.print(Text(f"  Timed out after {int(timeout)}s", style="yellow"))
        elif proc.returncode != 0:
            out.print(Text(f"  exit {proc.returncode}", style="yellow"))

    def compact(self, task: Any = None) -> None:
        """Collapse older turns in every conversation memory for the focused task's session."""
        target = self._active_task(task)
        out = self._task_console(target)
        sid = target.session_id if target is not None else self.session_id
        compacted = 0
        seen = set()
        for memories in self.deployment.memories.values():
            for memory in memories.values():
                if id(memory) not in seen and hasattr(memory, "compact"):
                    seen.add(id(memory))
                    compacted += memory.compact(sid)
        if compacted:
            out.print(Text(f"  Compacted {compacted} older turn{'s' if compacted != 1 else ''}", style="dim"))
        else:
            out.print(Text("  Nothing to compact yet", style="dim"))

    def sessions_command(self, args: list) -> None:
        """List recent sessions for this folder, or switch to one by number or id."""
        from modulus.core.sessions import find_session, list_sessions, session_label
        ws = os.environ.get("MODULUS_CWD") or os.getcwd()
        entries = list_sessions(self.deployment.name, ws)
        if not entries:
            self.console.print(Text("  No saved sessions for this folder yet", style="dim"))
            return
        if args and args[0] in ("delete", "rename"):
            self._manage_sessions(args, entries, ws)
            return
        if args:
            pick = args[0]
            found = find_session(entries, pick)
            chosen = found["id"] if found else None
            if chosen is None:
                self.console.print(Text(f"  No session matching {pick!r}", style="yellow"))
                return
            from modulus.core.sessions import record_session
            with self._input_lock:
                self.sent.move(self.session_id, chosen)
                self.session_id = chosen
            self._forget_scopes()
            # Each session has its own link: _restore_tasks reads the chosen one's
            self.reports_to = None
            self._restore_tasks()
            record_session(self.deployment.name, ws, chosen)
            app = getattr(self, "_textual_app", None)
            if app is not None and hasattr(app, "_restart_session_bus"):
                app._restart_session_bus()
            self.console.print(Text(f"  Switched to session {chosen}", style="dim"))
            return
        from modulus.core.session_bus import list_live_sessions

        live_ids = {str(s.get("session_id") or "") for s in list_live_sessions()}
        for i, e in enumerate(entries[:10], 1):
            live_mark = " [live]" if e["id"] in live_ids else ""
            mark = " (current)" if e["id"] == self.session_id else ""
            when = f"  {e['updated']}" if e.get("updated") else ""
            snip = f"  {session_label(e)}" if session_label(e) else ""
            self.console.print(
                Text(f"  {i}. {e['id']}{when}{snip}{live_mark}{mark}", style="bold" if mark else "dim")
            )

    def _manage_sessions(self, args: list, entries: list, ws: str) -> None:
        """/sessions delete <number, id or all> and /sessions rename <number or id> <name>."""
        from modulus.core.sessions import delete_session, find_session, rename_session
        name = self.deployment.name
        if args[0] == "rename":
            found = find_session(entries, args[1]) if len(args) > 1 else None
            if found is None or len(args) < 3:
                self.console.print(Text("  Use /sessions rename <number or id> <name>", style="yellow"))
                return
            rename_session(name, ws, found["id"], " ".join(args[2:]))
            self.console.print(Text(f"  Renamed session {found['id']}", style="dim"))
            return
        if len(args) < 2:
            self.console.print(Text("  Use /sessions delete <number, id or all>", style="yellow"))
            return
        if args[1] == "all":
            doomed = list(entries)
        else:
            found = find_session(entries, args[1])
            if found is None:
                self.console.print(Text(f"  No session matching {args[1]!r}", style="yellow"))
                return
            doomed = [found]
        for entry in doomed:
            delete_session(name, ws, entry["id"])
            self._clear_memories(entry["id"])
        self.console.print(Text(f"  Deleted {len(doomed)} session{'s' if len(doomed) != 1 else ''}", style="dim"))
        if any(e["id"] == self.session_id for e in doomed):
            from modulus.core.sessions import record_session
            self.session_id = secrets.token_hex(6)
            self._forget_scopes()
            record_session(name, ws, self.session_id, reports_to=self.reports_to)
            self._announce_restart(again=True)
            app = getattr(self, "_textual_app", None)
            if app is not None and hasattr(app, "_restart_session_bus"):
                app._restart_session_bus()
            self.console.print(Text("  That was this conversation: started a new one", style="dim"))

    def _forget_scopes(self) -> None:
        """The chat turns to another conversation: what the person allowed a job in this one doesn't go along."""
        for task in self.tasks.tasks.values():
            task.scope = None
            task.said = []

    def _clear_memories(self, session_id: str) -> None:
        """Drop a session's turns from every conversation memory."""
        seen = set()
        for memories in self.deployment.memories.values():
            for memory in memories.values():
                if id(memory) not in seen and hasattr(memory, "clear"):
                    seen.add(id(memory))
                    memory.clear(session_id)

    def rename_command(self, name: str, task: Any = None) -> None:
        """/rename <name>: name the focused task (and also rename the saved session on task 1)."""
        from modulus.core.sessions import record_session, rename_session
        target = self._active_task(task)
        out = self._task_console(target)
        if not name.strip():
            out.print(Text("  Use /rename <name>", style="yellow"))
            return
        clean = " ".join(name.split())[:60]
        if target is not None:
            target.title = clean
        if hasattr(self, "_notify_session_bus_tasks"):
            self._notify_session_bus_tasks()
        if target is None or target.id == 1:
            ws = os.environ.get("MODULUS_CWD") or os.getcwd()
            record_session(self.deployment.name, ws, self.session_id)
            rename_session(self.deployment.name, ws, self.session_id, name)
            out.print(Text(f"  Renamed this conversation to {clean!r}", style="dim"))
        else:
            out.print(Text(f"  Renamed task #{target.id} to {clean!r}", style="dim"))

    def delete_runs(self, args: list) -> None:
        """/runs delete <number, id or all>: forget unfinished runs (the numbers /runs shows)."""
        runs = self._resumable()
        if not args:
            self.console.print(Text("  Use /runs delete <number, id or all>", style="yellow"))
            return
        if args[0] == "all":
            doomed = runs
        else:
            wanted = args[0]
            if wanted.isdigit() and 1 <= int(wanted) <= len(runs) and len(wanted) < 4:
                doomed = [runs[int(wanted) - 1]]
            else:
                doomed = [r for r in runs if r.id.startswith(wanted)][:1]
        if not doomed:
            self.console.print(Text("  No matching unfinished run: /runs lists them", style="yellow"))
            return
        for record in doomed:
            record.remove()
        self.console.print(Text(f"  Deleted {len(doomed)} run{'s' if len(doomed) != 1 else ''}", style="dim"))

    def budget_command(self, args: list[str]) -> None:
        def amount(word: str) -> float | None:
            if word.lower() in ("off", "none", "0"):
                return None
            value = float(word.lstrip("$"))
            if value <= 0:
                raise ValueError
            return value
        try:
            if args and args[0].lower() == "session":
                if len(args) > 1:
                    self.session_limit = amount(args[1])
            elif args and args[0].lower() in ("default", "reset"):
                self.request_limit = None
            elif args and args[0].lower() in ("off", "none", "0"):
                # Off is off: no cap on a reply (not the flows' max_cost, nor their agents') and none on the
                # chat, for replies that are running too. AUTO_MAX_COST and the monthly [budget] still apply.
                self.request_limit = NO_LIMIT
                self.session_limit = None
                with self._input_lock:
                    running = [t.event for t in self.tasks.tasks.values() if t.event is not None]
                for event in running:
                    if event.budget is not None:
                        event.budget.lift()
            elif args:
                self.request_limit = amount(args[0])
        except ValueError:
            self.console.print(Text("  Use /budget 5, /budget session 20, /budget off, or /budget default",
                                    style="yellow"))
            return
        if self.request_limit == NO_LIMIT:
            per = "any amount"
        elif self.request_limit is not None:
            per = money(self.request_limit)
        else:
            per = "the flow's own max_cost"
        session = (f"{money(self.session_limit)}, {money(self.spent['cost'])} spent so far"
                   if self.session_limit is not None else f"no limit ({money(self.spent['cost'])} spent so far)")
        self.console.print(Text.assemble(("  Each reply may cost ", "dim"), (per, "bold"), (" · this chat: ", "dim"),
                                         (session, "bold")))
        if self.request_limit == NO_LIMIT:
            from modulus.core.budget import load_budget_config
            monthly = load_budget_config(getattr(self.deployment, "root", None))
            auto = self._auto_limits()[1]
            caps = [*([f"automatic turns' AUTO_MAX_COST ({money(auto)})"] if auto > 0 else []),
                    *([f"the project's monthly [budget] ({money(monthly.monthly)})"] if monthly else [])]
            if caps:
                self.console.print(Text(f"  Lifted for every flow and agent. Still in force: {', '.join(caps)}",
                                        style="dim"))

    def _notes_memories(self) -> list[NotesMemory]:
        """Return unique NotesMemory instances across the deployment (deduplicated by resolved folder)."""
        seen: set[str] = set()
        result: list[NotesMemory] = []
        for memories in self.deployment.memories.values():
            for memory in memories.values():
                if isinstance(memory, NotesMemory):
                    key = str(memory.folder().resolve())
                    if key not in seen:
                        seen.add(key)
                        result.append(memory)
        return result

    def _confirm(self, prompt: str) -> bool:
        """Ask the user for yes/no confirmation."""
        app = getattr(self, "_textual_app", None)
        if app is not None and hasattr(app, "ask_user_question"):
            answer = app.ask_user_question(prompt, ["Yes", "No"])
            return answer.strip().lower() in ("y", "yes")
        self.console.print(Text(f"  {prompt} [y/N] ", style="yellow"), end="")
        reply = self.read()
        return bool(reply and reply.strip().lower() in ("y", "yes"))

    def memory_command(self, args: list[str]) -> None:
        """List saved persistent notes for this repository, or forget one after confirming."""
        stores = self._notes_memories()
        if not stores:
            self.console.print(Text("  No persistent notes memory configured.", style="dim"))
            return
        if not args:
            any_notes = False
            for store in stores:
                notes = store.list_notes()
                if not notes:
                    continue
                any_notes = True
                self.console.print(Text(f"  {store.folder()}", style="dim"))
                for note in notes:
                    desc = f" — {note.description}" if note.description else ""
                    self.console.print(Text(f"    {note.name} ({note.type}){desc}"))
            if not any_notes:
                self.console.print(Text("  No saved notes for this repository.", style="dim"))
            return
        if args[0] == "forget":
            name = " ".join(args[1:]).strip()
            if not name:
                self.console.print(Text("  Usage: /memory forget <name>", style="dim"))
                return
            for store in stores:
                note = store.read(name)
                if note is not None:
                    if not self._confirm(f"Delete note '{note.name}'?"):
                        self.console.print(Text("  Cancelled.", style="dim"))
                        return
                    if store.delete(note.name):
                        self.console.print(Text(f"  Forgot note '{note.name}'.", style="dim"))
                    return
            self.console.print(Text(f"  No note named '{name}'.", style="dim"))
            return
        self.console.print(Text("  Usage: /memory [forget <name>]", style="dim"))

    def print_cost(self, out: Any = None) -> None:
        out = out or self.console
        s = self.spent
        if not s["requests"]:
            out.print(Text("  Nothing spent yet", style="dim"))
            return
        from modulus.core.resources.runtime.dashboard.inspector import on_subscription
        covered = " (subscription)" if not s["cost"] and on_subscription(self.deployment) else ""
        out.print(Text.assemble(("  This chat: ", "dim"), (money(s["cost"]), "bold"),
                                (f"{covered} over {s['requests']} repl{'y' if s['requests'] == 1 else 'ies'} · "
                                 f"{tokens(s['input'])} tokens sent, {tokens(s['output'])} written", "dim")))
        for agent, dollars in sorted(s["agents"].items(), key=lambda x: -x[1]):
            share = dollars * 100 / s["cost"] if s["cost"] else 0
            out.print(Text(f"    {agent:<16} {money(dollars):>8}  {share:3.0f}%", style="dim"))
        tasks_mgr = getattr(self, "tasks", None)
        if tasks_mgr is not None and len(tasks_mgr.tasks) > 1:
            out.print(Text("  By task:", style="dim"))
            for t in tasks_mgr.tasks.values():
                ts = t.spent
                req = ts["requests"]
                label = f"#{t.id} {clip(t.title, 24)}"
                out.print(Text(
                    f"    {label:<28} {money(ts['cost']):>8}  ({req} repl{'y' if req == 1 else 'ies'})",
                    style="dim",
                ))

    def _resumable(self):
        try:
            return self.deployment.run_store.resumable()
        except Exception:
            return []

    def print_runs(self) -> None:
        runs = self._resumable()
        if not runs:
            self.console.print(Text("  No unfinished runs", style="dim"))
            return
        for n, record in enumerate(runs, 1):
            info = record.describe()
            when = time.strftime("%b %d %H:%M", time.localtime(info["started"] or 0))
            self.console.print(Text.assemble((f"  {n}. ", "bold"), (info["id"][:8], ACCENT), (f"  {info['status']}", "yellow"),
                                             (f"  {when}", "dim"), (f"  at {info['step']}" if info.get("step") else "", "dim")))
            self.console.print(Text("     " + clip(info["text"], max(self.console.width - 8, 10)), style="dim"))
        self.console.print(Text("  /resume to carry on with the first, /resume <number or id> for another", style="dim"))

    def resume(self, which: str | None = None, task: Any = None):
        """Carry on with a paused, failed or cut-off run, from the step it was on."""
        target = self._active_task(task)
        out = self._task_console(target)
        try:
            record = self.deployment.run_store.find(which)
        except ValueError as e:
            out.print(Text(f"  {e}", style="yellow"))
            out.print()
            return None
        if record is None:
            out.print(Text(f"  No unfinished run {which!r}: /runs lists them" if which else "  No unfinished runs",
                           style="yellow"))
            out.print()
            return None
        info = record.describe()
        out.print(Text.assemble(("  Resuming ", "dim"), (record.id[:8], ACCENT),
                                (f" from {info['step']}" if info.get("step") else "", "dim"), (": ", "dim"),
                                (clip(info["text"], max(self.console.width - 40, 10)), "")))
        if record.data.get("session_id"):
            if target is not None:
                # The scope is the last request's: a run of another conversation, or of an earlier request, had its own
                latest = next((r for r in self.deployment.run_store.list()
                               if r.data.get("session_id") == record.data["session_id"]), None)
                if target.session_id != record.data["session_id"] or latest is None or latest.id != record.id:
                    target.scope = None
                    target.said = []
                target.session_id = record.data["session_id"]
            if target is None or target.id == 1:
                self.session_id = record.data["session_id"]
        deployment = self.deployment
        event = deployment.new_event(record.data["node"])
        if not self._limit(event):
            return None
        if target is None:
            return self._watch(event, lambda activity: deployment.resume(record.id, activity.on_event, event))
        with self._input_lock:
            target.started = time.monotonic()
            self._request_began(target, info["text"])

        def carry_on(activity):
            with with_scope(target.scope, target.said):
                return deployment.resume(record.id, self._noting_merge(target, activity.on_event), event)
        ended = self._watch(event, carry_on)
        self._settle(target, event)
        self._push_done(target, self._publish_task_done(target, cost=event.cost))
        return ended

    def print_trace(self, task: Any = None) -> None:
        target = self._active_task(task)
        out = self._task_console(target)
        last = target.last if target is not None else self.last
        if last is None and (target is None or target.id == 1):
            last = self.last
        if last is None or not last.trace:
            out.print(Text("  Nothing to show yet: send a message first", style="dim"))
            return
        for flow in last.trace:
            out.print(Rule(Text(f"flow {flow['flow']}", style="bold"), style="dim", align="left"))
            for entry in flow.get("steps") or []:
                self._trace_step(entry, 0, console=out)

    def _trace_step(self, st: dict[str, Any], depth: int, console: Any = None) -> None:
        out = console if console is not None else self.console
        def pad(r, extra=0):
            return Padding(r, (0, 0, 0, depth * 2 + extra))
        if st.get("step") is None:
            out.print(pad(Text(str(st.get("error")), style="red")))
            return
        real = st.get("agent") or st["step"]
        # A run saved before there were titles has none
        name = clean_title(st.get("title")) or real
        details = [d for d in [
            real if name != real else None,
            f"as {st['step']}" if st.get("agent") and st["step"] != st.get("agent") else None,
            st.get("model") or (st.get("type") if not st.get("agent") else None),
            f"round {st['round']}" if (st.get("round") or 1) > 1 else None,
            duration(st.get("elapsed", 0)),
            f"context {tokens(st['tokens']['context_used'])}/{tokens(st['tokens']['context'])}"
            if st.get("tokens") and st["tokens"].get("context") else None,
        ] if d]
        out.print(pad(Text.assemble(("⏺ ", ACCENT), (name, "bold"), ("  " + " · ".join(details), "dim"))))
        if st.get("thinking"):
            out.print(pad(Text("✻ " + clip(st["thinking"], 300), style="dim italic"), 2))
        for call in st.get("tool_calls") or []:
            out.print(pad(Text.assemble(("⏺ ", "red" if call.get("is_error") else "green"), (call["name"], "bold"),
                                        f"({short_args(call.get('arguments'))})",
                                        (f"  {call['purpose']}" if call.get("purpose") else "", "dim")), 2))
            result = str(call.get("result") or "").strip().splitlines()
            shown = "\n".join(result[:6]) + (f"\n… +{len(result) - 6} lines" if len(result) > 6 else "")
            out.print(pad(Text("⎿  " + (shown or "(nothing)"), style="dim"), 4))
        for warning in st.get("warnings") or []:
            out.print(pad(Text("⚠ " + warning, style="yellow"), 2))
        if st.get("error"):
            out.print(pad(Text("✕ " + st["error"], style="red"), 2))
        for inner in st.get("trace") or []:
            self._trace_step(inner, depth + 1, console=out)
        output = str(st.get("output") or "").strip()
        if output:
            lines = output.splitlines()
            # An agent's answer whole: the transcript has only the start of one that was sent back
            most = len(lines) if st.get("agent") else 20
            shown = "\n".join(lines[:most]) + (f"\n… +{len(lines) - most} lines" if len(lines) > most else "")
            out.print(pad(Text(shown), 2))
        if st.get("route"):
            to = "done" if st["route"]["to"] == "@exit" else st["route"]["to"]
            out.print(pad(Text.assemble(("⎿  ", "dim"), (st["route"]["label"], f"bold {ACCENT}"), f" → {to}",
                                        (f"  ({st['route']['how']})", "dim")), 2))
        elif st.get("next"):
            out.print(pad(Text("⎿  → " + ", ".join(st["next"]), style="dim"), 2))


# restart_argv's `profile` when it isn't known: the command line's --profile stays
KEEP: Any = object()


def restart_argv(session_id: str | None, argv: list[str] | None = None, profile: str | None = KEEP) -> list[str]:
    """
    The command line that starts this chat again with its conversation: the same command, without what only made
    sense once (-c, --resume, -m and their values), and with --resume of this session. --reports-to goes too: the
    link is saved with the session, and the option is refused while the coordinator is closed. So does --approvals: the
    mode in use now, which /approvals may have changed, is among the settings the chat hands over (session_settings).
    `profile` replaces its --profile (None: the default, without one).
    """
    import sys
    argv = list(sys.argv if argv is None else argv)
    program = argv[0] if argv else ""
    start = [os.path.abspath(program)] if os.path.basename(program) == "modulus" and os.path.isfile(program) else \
        [sys.executable, "-m", "modulus.main"]
    dropped = ["--resume", "-r", "--message", "-m", "--reports-to", "--approvals"] + (["--profile"] if profile is not KEEP else [])
    rest, skip = [], False
    for arg in argv[1:]:
        if skip:
            skip = False
            continue
        if arg in dropped:
            skip = True
            continue
        if arg in ("--continue", "-c") or arg.startswith(tuple(f"{d}=" for d in dropped if d.startswith("--"))):
            continue
        rest.append(arg)
    if profile is not KEEP and profile is not None:
        rest += ["--profile", profile]
    return start + rest + (["--resume", session_id] if session_id else ["--continue"])
