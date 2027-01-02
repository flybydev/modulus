# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What reaches a task other than from its own prompt: the automatic messages of its watchers and workers, which wait while
automatic turns are paused, messages from other sessions (`deliver_session_message`), and input from an attached viewer or
`modulus send` (`deliver_attached_input`), with what is refused from there.
"""

from __future__ import annotations

from typing import Any

from rich.text import Text

from modulus.core.approvals import scope
from modulus.core.resources.inbox import AUTOMATIC_PREFIX, is_automatic
from modulus.core.sessions import messages
from modulus.core.sessions.brief import read as read_brief
from modulus.terminal.commands import settings_commands
from modulus.terminal.host import ChatHost
from modulus.terminal.sessions import jobs
from modulus.terminal.sessions.reporting import ReportNotice
from modulus.terminal.sessions.sent import AttachedText, SentText, put, take_off, with_id
from modulus.terminal.tasks.task import Task, TaskConsole


class DeliveryMixin(ChatHost):
    """Mixin for TerminalChat: messages its tasks get from programs, other sessions and viewers."""

    def _deliver_automatic(self, task: Task, text: str) -> None:
        if task.inbox is not None:
            reason = task.inbox.check_auto_limit()
            if reason is not None:
                # Reports wait in the mailbox, and their notice comes again and again
                if holds := not isinstance(text, ReportNotice):
                    with self._input_lock:
                        task.held.add(text)
                self.say_paused(task, reason, save=holds)
                return
        with self._input_lock:
            if task.id not in self.tasks.tasks:
                return
            task.queued.append(text)
        self.wake(task)

    def wake(self, task: Task) -> None:
        """Have the screen start a task's next queued message, when it can; without one, the chat's own loop does."""
        hook = self._on_inbox_deliver
        if hook is not None:
            hook(task)

    def say_paused(self, task: Task, reason: str, save: bool = True) -> None:
        """Say once that a task's automatic turns are paused, and (with `save`) save what waits for them."""
        if task.inbox.mark_paused_notified():
            TaskConsole(self, task).print(Text(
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
                if waited := [*([wakeups] if wakeups else []), *(one for one in sent if self.sent.joins(task, one))]:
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
        from modulus.core.sessions.bus import format_session_message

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
        self.wake(task)
        if not id:
            return target_id
        when = {"priority": priority, "queued": busy, "ahead": ahead} if priority else {}
        return {"id": kept, "state": "queued", "task": target_id, **when}

    ATTACH_COMMANDS = frozenset({"/new", "/compact", "/undo", "/diff", "/context", "/rewind", "/budget", "/watchers",
                                 "/cost", "/usage", "/profile", "/hooks", "/parallel", "/plan", *settings_commands.COMMANDS})

    # The ones that only read or set what the chat holds: they run at once, while a request runs too
    LIVE_COMMANDS = frozenset({"/budget", "/cost", "/usage", "/watchers", "/hooks", "/profile", "/parallel",
                               "/plan", *(c for c in settings_commands.COMMANDS if c != "/compact")})

    def deliver_attached_input(self, task_id: int, text: str, sender: str = "", id: str = "", priority: str = "",
                               brief: dict[str, Any] | None = None, from_person: bool = False) -> dict[str, Any]:
        """Input from an attached viewer or `modulus send`: the person's own input (not session data), marked as attached.

        Only plain text and an allow-list of commands are accepted; stop is `/parallel stop #id`. It never
        answers an open question: a message for a busy task waits its turn. Returns `queued` (it waits), and
        `output` for a command that ran at once. `sender` is the session whose agent sent it, if one did. With an `id`,
        how the message stands too: one that was sent before isn't run again. With a `priority`, the one it has: a request
        isn't taken in by the running one, so "now" is "next"; and how many messages have their turn before it (`ahead`).
        A `brief` only the session this one reports to can give; its fields that mean nothing here are named (`ignored`).
        `from_person`: it's known to be typed by the person, which saving a rule needs.
        """
        from modulus.terminal.screen.console import capture_output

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
        if (sender or not from_person) and [word.lower() for word in text.split()[:2]] == ["/permissions", "allow"]:
            raise ValueError("only the person saves a rule for good, in a terminal or modulus attach: no rule was saved")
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
                if busy := task.id in app._busy_tasks or task.status in ("running", "waiting"):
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
            TaskConsole(self, task).print(app._format_queued_transcript(AttachedText(text)))
            with self.sent.at_once(kept), capture_output() as printed:
                self.handle(text, task=task)
            return {"queued": False, "output": printed.getvalue().strip(), **stands("done")}
        if busy:
            self.wake(task)
            self._notify_session_bus_tasks()
            return {"queued": True, **stands("queued")}
        TaskConsole(self, task).print(app._format_queued_transcript(AttachedText(text)))
        app._dispatch_text(text, task=task)
        # Before the sender hears that it's taken: a coordinator that ends its request next sees this session at work
        self._notify_session_bus_tasks()
        return {"queued": False, **stands("started")}
