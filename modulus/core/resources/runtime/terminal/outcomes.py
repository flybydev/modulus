# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What became of a request, told to the session this one reports to (`modulus --reports-to`): that it finished, failed or
was stopped, whether its work was merged, and whether anything follows or the session is idle now. The chat sends it,
not the agent, so a worker can't forget to. A merge that goes on after its request (modulus/core/merge_queue.py) has a
report of its own, `push_merge`.

`push_outcome` is the only place that knows how an outcome reaches the coordinator: through its mailbox
(modulus/core/reports.py), so one that's closed or restarting gets it when it's back.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.text import Text

from modulus.core import merge_queue, reports
from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.terminal.formatting import duration
from modulus.core.resources.runtime.terminal.host import ChatHost
from modulus.core.resources.runtime.terminal.task import Task, _TaskConsole

# The kind of these reports (reports.Report.kind)
OUTCOME = "outcome"
# What a flow's `merge` event says of a request's work, passed on in `task_done`
MERGE_FIELDS = ("merged", "queued", "commit", "branch", "worktree", "why_not_merged")
# The room for a result or an error in an outcome, in bytes as JSON: several can come in one turn of the coordinator
MAX_RESULT_BYTES = 24 * 1024
# The same for the whole message, whose reasons and queued messages have no limit of their own
MAX_OUTCOME_BYTES = 30 * 1024


def push_outcome(coordinator: str, text: str, *, session_id: str, task_id: int, report_id: str | None = None,
                 if_gone: Path | None = None) -> str | None:
    """
    Give the session `coordinator` an outcome of `session_id`, which reports to it. It's news in the coordinator's
    mailbox: delivered until a turn that was given it has ended, then gone. Returns why it couldn't be kept, or None.
    With `if_gone` (a lock file this process holds) it's news only if this process dies first; the outcome itself, with
    the same `report_id`, takes its place.
    """
    try:
        report = reports.Report(
            report_id or f"outcome-{uuid.uuid4().hex}", OUTCOME, coordinator, session_id,
            f"--- Report from session {session_id}, task #{task_id} ---\n{text}",
            summary=quoted(text), data={"task": task_id})
        if if_gone is not None:
            reports.post_if_gone(report, if_gone)
            return None
        reports.post(report)
        if report_id is not None:
            reports.forget_if_gone(coordinator, report_id)
    except Exception as exc:
        # A full disk, say: a request that ended well mustn't fail for it
        return f"{type(exc).__name__}: {exc}"
    return None


def push_merge(coordinator: str, branch: str, facts: dict[str, Any], said: str, *, session_id: str, task_id: int,
               if_gone: Path | None = None) -> str | None:
    """
    Give the coordinator the outcome of a queued merge of `branch`: its facts, as the `merge` event has them, and what
    else there is to say (`said`). `if_gone` and the result are push_outcome's.
    """
    text = "\n\n".join(part for part in (f"The queued merge of {branch} ended.\n{merge_line(facts)}", said.strip()) if part)
    return push_outcome(coordinator, capped(text, MAX_OUTCOME_BYTES), session_id=session_id, task_id=task_id,
                        report_id=f"merge-{re.sub(r'[^A-Za-z0-9_-]', '-', branch)}", if_gone=if_gone)


def capped(text: str, room: int = MAX_RESULT_BYTES) -> str:
    """`text`, or as much of its start as fits in `room` bytes of JSON, saying that it was cut."""
    if len(json.dumps(text)) <= room:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if len(json.dumps(text[:middle])) <= room else (low, middle - 1)
    return f"{text[:low]}\n[cut here: the first {low} of {len(text)} characters]"


def quoted(text: str, limit: int = 160) -> str:
    """A message in one line, to say which one is meant."""
    line = " ".join(text.split())
    return f'"{line if len(line) <= limit else line[:limit - 3] + "..."}"'


def merge_line(facts: dict[str, Any]) -> str:
    """Whether a request's work was merged, in a sentence; nothing when its flow didn't say."""
    if "merged" not in facts:
        return ""
    branch, worktree = facts.get("branch"), facts.get("worktree")
    if facts.get("queued"):
        return (f"Queued to merge: the work is on branch {branch}, in {worktree}. It isn't merged yet: how that goes "
                f"comes in a report of its own.")
    if facts["merged"]:
        commit = str(facts.get("commit") or "")[:10]
        return f"Merged into {branch}{f' as commit {commit}' if commit else ''}."
    where = " in ".join(part for part in (f"on branch {branch}" if branch else "", str(worktree or "")) if part)
    if where and not branch:
        where = f"in {where}"
    why = str(facts.get("why_not_merged") or "no reason was given").rstrip(".")
    return f"Not merged: {why}{f'. The work is {where}' if where else ''}."


def kept_work(event: Any) -> dict[str, Any]:
    """Where a failed or stopped request left work that isn't merged: its flow keeps the worktree for resuming it."""
    from modulus.core.worktree import has_work

    info = getattr(getattr(event, "record", None), "data", {}).get("worktree")
    if not isinstance(info, dict) or not has_work(info):
        return {}
    how = "was stopped" if event.cancel.is_set() or (event.error or {}).get("stopped") else "failed"
    path = str(info.get("path") or "")
    return {"merged": False, "branch": info.get("branch"), **({"worktree": path} if os.path.isdir(path) else {}),
            "why_not_merged": f"the request {how} before its work was merged"}


def _outcome_text(done: dict[str, Any], request: str, after: list[str]) -> str:
    """An outcome in words. The facts come first, so a cut answer never hides them."""
    status = done.get("status")
    head = {"done": "finished (done)", "error": "failed (error)"}.get(str(status), str(status))
    spent = [money(done["cost"])] if done.get("cost") is not None else []
    if done.get("elapsed"):
        spent.append(duration(done["elapsed"]))
    if done.get("questions") is not None:
        spent.append(f"{done['questions']} question{'' if done['questions'] == 1 else 's'} asked")
    lines = [f"{head}: {quoted(request)}", merge_line(done), " · ".join(spent), *after]
    said = str(done.get("result") or done.get("error") or "").strip()
    if said:
        lines += ["", "Error:" if status == "error" else "Result:", capped(said)]
    elif status == "done":
        lines += ["", "It gave no answer."]
    return "\n".join(line for n, line in enumerate(lines) if line or n > 2)


class OutcomesMixin(ChatHost):
    """Mixin for TerminalChat: what a request came to, and telling the session this one reports to."""

    # The app is closing, and what it had left was told: a request's thread that ends after that adds nothing
    _outcomes_over = False

    def _noting_merge(self, task: Task, on_event: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
        """`on_event`, also keeping what a flow's `merge` event says for the request's `task_done`."""
        def heard(event: dict[str, Any]) -> None:
            if event.get("event") == "merge":
                task.merge = {key: event[key] for key in MERGE_FIELDS if event.get(key) is not None}
            on_event(event)
        return heard

    def _request_began(self, task: Task, text: str) -> None:
        """A request starts in `task` (caller holds _input_lock)."""
        task.merge = {}
        task.untold = text

    def _settle(self, task: Task, event: Any) -> None:
        """Set how a request ended on its task: done, error or stopped."""
        left = kept_work(event) if event.error and not task.merge else {}
        with self._input_lock:
            task.elapsed = time.monotonic() - task.started
            task.merge = task.merge or left
            if event.cancel.is_set() or (event.error and event.error.get("stopped")):
                task.status = "stopped"
            elif event.error:
                task.status = "error"
                task.error = str(event.error.get("message") or event.error)
            else:
                task.status = "done"
                task.result = (event.response or "").strip()
            task.doing = task.status

    def _message_started(self, task: Task, text: str) -> None:
        """A message is being handled: when it's one that waited in the queue, it wasn't lost."""
        with self._input_lock:
            for waited in task.sent:
                if self._pastes.expand(waited).strip() == text:
                    task.sent = [one for one in task.sent if one is not waited]
                    return

    def _take_lost(self, task: Task) -> list[str]:
        """A line for each queued message that's no longer queued and never ran (caller holds _input_lock)."""
        lost = [one for one in task.sent if not any(one is queued for queued in task.queued)]
        task.sent = [one for one in task.sent if not any(one is gone for gone in lost)]
        return [f"The queued message {quoted(one)} didn't run: it was removed from the queue, or changed there."
                for one in lost]

    def _what_follows(self, task: Task) -> str:
        """What the task does next, or that it's idle, and which merges still go on (caller holds _input_lock)."""
        merging, waiting = merge_queue.going_line(merge_queue.going()), len(task.queued)
        follows = self._next_or_idle(task, [merging] if merging and not waiting else [])
        return f"{follows}\nMeanwhile, {merging}." if merging and waiting else follows

    def _next_or_idle(self, task: Task, merging: list[str]) -> str:
        waiting = len(task.queued)
        task.more_to_come = bool(waiting) and task.status != "stopped"
        if waiting:
            messages = f"{waiting} queued message{'' if waiting == 1 else 's'}"
            if task.more_to_come and task.held_by_question():
                return f"Waiting: {messages} left, which can't start until a question it asked is answered."
            if task.more_to_come:
                return f"Not idle: {messages} left, and the next starts now."
            return (f"Idle, but {messages} didn't run, and won't until another message is sent: "
                    + ", ".join(quoted(one, 80) for one in task.queued))
        monitors = self.background(task).monitor_count
        helpers = sum(w["kind"] == "helper" for w in task.inbox.list_watchers()) if task.inbox is not None else 0
        kept = len(task.inbox.kept_questions()) if task.inbox is not None else 0
        others = [t.id for t in self.tasks.tasks.values() if t is not task and t.status in ("running", "waiting")]
        going = [f"{count} {what}{'' if count == 1 else 's'} {'is' if count == 1 else 'are'} still {doing}"
                 for count, what, doing in ((monitors, "monitor", "running, and can wake it"),
                                            (helpers, "background helper", "running, and will wake it"),
                                            (kept, "question", "waiting for an answer")) if count]
        going += [f"task #{tid} is still running" for tid in sorted(others)] + merging
        return f"Idle, but {'; '.join(going)}." if going else "Idle, with nothing queued."

    def _push_done(self, task: Task, done: dict[str, Any] | None) -> None:
        """Tell the coordinator a request ended: `done` is its `task_done` message."""
        with self._input_lock:
            request, task.untold = task.untold, None
            if not self.reports_to or done is None or request is None:
                return
            after = [*self._take_lost(task), self._what_follows(task)]
        self._push(task, _outcome_text(done, request, after))

    def _idle_notice(self, task: Task) -> str | None:
        """
        What to tell the coordinator once a task has run all it had, or None (caller holds _input_lock): that it's
        idle, when the last outcome said more would follow, and which queued messages never ran.
        """
        if not self.reports_to:
            return None
        lost = self._take_lost(task)
        if not lost and (not task.more_to_come or (task.queued and task.status != "stopped")):
            return None
        return "\n".join([*lost, self._what_follows(task)])

    def _tell_dismissed(self, task: Task) -> None:
        """The task is gone: tell the coordinator about messages that were still queued in it."""
        with self._input_lock:
            unrun, task.sent = task.sent, []
        if unrun:
            self._push(task, "\n".join(f"The queued message {quoted(one)} didn't run: its task was dismissed."
                                       for one in unrun))

    def _tell_closing(self) -> None:
        """The session is closing: tell the coordinator what it leaves unfinished. Queued merges stop, and tell it too."""
        left = []
        merge_queue.close()
        with self._input_lock:
            for task in self.tasks.tasks.values():
                lines = [f"The session closed while this ran: {quoted(task.untold)}"] if task.untold is not None else []
                lines += [f"The queued message {quoted(one)} didn't run: the session closed." for one in task.sent]
                task.sent, task.untold = [], None
                if lines:
                    left.append((task, "\n".join(lines)))
        for task, text in left:
            self._push(task, text)
        self._outcomes_over = True

    def _push(self, task: Task, text: str) -> None:
        if not self.reports_to or self._outcomes_over:
            return
        problem = push_outcome(self.reports_to, capped(text, MAX_OUTCOME_BYTES), session_id=self.session_id, task_id=task.id)
        if problem:
            _TaskConsole(self, task).print(Text(
                f"  Session {self.reports_to[:8]}, which this one reports to, wasn't told: {problem}", style="yellow"))
