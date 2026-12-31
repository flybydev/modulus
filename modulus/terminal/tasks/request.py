# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Running a request of a task, from its text to the reply on the screen (`run_request`): whose words it is and what they
grant (@scope, a coordinator's brief), what it may spend, the run with its progress, and what it cost.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from rich.live import Live
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from modulus.core.approvals import scope
from modulus.core.resources.agent.budget import Budget
from modulus.core.resources.attachments import with_images
from modulus.core.resources.human import asking, steering, worker_info
from modulus.core.resources.inbox import is_automatic
from modulus.core.resources.llm.prices import money
from modulus.core.sessions.brief import Work, with_brief
from modulus.core.sessions.messages import DROPPED
from modulus.terminal.host import ChatHost
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.formatting import ACCENT, duration, tokens
from modulus.terminal.sessions.outcomes import quoted
from modulus.terminal.sessions.reporting import answering_workers
from modulus.terminal.tasks.task import Task, _clip_title, _TaskConsole

# How a message starts that the person (or, in a worker, the session it reports to) didn't send. Up to 0.74
# agents could start tasks: saved conversations still have those messages
NOT_THE_PERSONS = ("[automatic]", "[agent-started", "[from session ")


class RequestMixin(ChatHost):
    """Mixin for TerminalChat: running the requests of its tasks."""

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
        from modulus.core.sessions.bus import agent_session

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
            from modulus.core.serving.deployment import Event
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
        from modulus.core.resources.inbox import with_inbox
        from modulus.core.resources.notify import with_notifier

        text, images, problems = self._images.resolve(text, Path(os.environ.get("MODULUS_CWD") or os.getcwd()))
        for problem in problems:
            task_console.print(Text(f"  {problem}", style="yellow"))
        is_auto_turn = is_automatic(text)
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

        # Piped input: the request runs while this waits for it
        if (
            self._textual_app is None
            and task.id == self.tasks.focused
            and threading.current_thread() is threading.main_thread()
        ):
            def work(activity):
                with (with_notifier(self._get_notifier()), unattended_reporter(reporter), auto_ctx, with_images(images),
                      scope.with_scope(task.scope, task.said), self._briefed(task, event)):
                    return deployment.push(self.node, text, task.session_id,
                                           self._noting_merge(task, activity.on_event), event)

            res = self._watch(
                event,
                work,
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
        task.steer_now.clear()
        try:
            with (
                asking(ask),
                steering(drain, task.steer_now), answering_workers(self, task),
                with_inbox(inbox),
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

    def _count(self, activity: Activity, task: Task | None = None) -> None:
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

    # ---------- the run and its reply on the screen ----------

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
        activity = Activity(self.console, self.show_thinking, self.reports)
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

        def drain_questions(live):
            while not questions.empty():
                self._answer(questions.get(), live, activity, event)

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
            while worker.is_alive():
                try:
                    drain_questions(live)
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
            if owner.activity is activity:
                owner.activity = None
            with self._input_lock:
                self._in_watch = False
                if self._selected_queued is not None:
                    self._commit_selected_queued(delete_if_empty=False)
                    self._selected_queued = None
                    self._draft, self._saved_draft = self._saved_draft, ""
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
