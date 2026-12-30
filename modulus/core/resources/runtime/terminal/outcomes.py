# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What became of a request, told to the session this one reports to (`modulus --reports-to`): that it finished, failed or
was stopped, whether its work was merged, and whether anything follows or the session is idle now. The chat sends it,
not the agent, so a worker can't forget to. A merge that goes on after its request (modulus/core/merge_queue.py) has a
report of its own, `push_merge`. A request that took several rounds is told with the answers of the earlier ones too
(rounds.py).

A request that's over isn't a job that's done: while the task coordinates workers that are at it (jobs.py), the outcome
says that the job is open. What such a task does with its workers' reports is told only when something changed for the
coordinator, because each report costs it a turn. What it said meanwhile is kept (jobs.py) and goes with the next outcome.

What's known as fields is in the report's `data` too, so a program can check a claim at its source. Secrets are taken out
of all of it, before anything is cut: half a key isn't recognized any more.

`push_outcome` is the only place that knows how an outcome reaches the coordinator: through its mailbox
(modulus/core/reports.py), so one that's closed or restarting gets it when it's back.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, TypeVar

from rich.text import Text

from modulus.core import merge_queue, reports
from modulus.core.crash import scrub_secrets, scrub_value
from modulus.core.protocol import OUTCOME
from modulus.core.resources.agent import CUT_SHORT
from modulus.core.resources.human import ends_with_question
from modulus.core.resources.inbox import is_automatic
from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.deployment_agents import on_subscription
from modulus.core.resources.runtime.terminal.formatting import duration
from modulus.core.resources.runtime.terminal.host import ChatHost
from modulus.core.resources.runtime.terminal.jobs import Job, busy
from modulus.core.resources.runtime.terminal.rounds import (
    Round,
    ask_flow,
    cut_short,
    cut_to,
    earlier,
    json_size,
    last_agent_cut,
    read_risks,
    read_rounds,
    told,
)
from modulus.core.resources.runtime.terminal.task import Task, _TaskConsole

# What a flow's `merge` event says of a request's work, passed on in `task_done`
MERGE_FIELDS = ("merged", "queued", "commit", "branch", "worktree", "why_not_merged", "tests", "files")
# How many of the changed files the text names
NAMED_FILES = 3
# The room for a result or an error in an outcome, in bytes as JSON: several can come in one turn of the coordinator
MAX_RESULT_BYTES = 24 * 1024
# The same for the whole message, whose reasons and queued messages have no limit of their own
MAX_OUTCOME_BYTES = 30 * 1024
# For why work wasn't merged, which comes before how the job stands: that must not be what's cut
MAX_REASON_BYTES = 4 * 1024

_SAYS_UNCOMMITTED = re.compile(r"\b(uncommitted|not (yet )?committed|(isn't|aren't) committed)\b", re.IGNORECASE)

T = TypeVar("T")


def push_outcome(coordinator: str, text: str, *, session_id: str, task_id: int, report_id: str | None = None,
                 if_gone: Path | None = None, data: dict[str, Any] | None = None) -> str | None:
    """
    Give the session `coordinator` an outcome of `session_id`, which reports to it. It's news in the coordinator's
    mailbox: delivered until a turn that was given it has ended, then gone. Returns why it couldn't be kept, or None.
    With `if_gone` (a lock file this process holds) it's news only if this process dies first; the outcome itself, with
    the same `report_id`, takes its place. `data` is what of it is known as fields (docs/protocol.md).
    """
    try:
        text = scrub_secrets(text)
        report = reports.Report(
            report_id or f"outcome-{uuid.uuid4().hex}", OUTCOME, coordinator, session_id,
            f"--- Report from session {session_id}, task #{task_id} ---\n{text}",
            summary=quoted(text), data={"task": task_id, **scrub_value(data or {})})
        if if_gone is not None:
            reports.post_if_gone(report, if_gone)
            return None
        reports.post(report)
        if report_id is not None:
            # It's told: a failure now mustn't have it told again
            with contextlib.suppress(OSError):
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
    head = "\n".join(line for line in (f"The queued merge of {branch} ended.", merge_line(facts), evidence_line(facts)) if line)
    text = "\n\n".join(part for part in (head, said.strip()) if part)
    return push_outcome(coordinator, capped(scrub_secrets(text), MAX_OUTCOME_BYTES), session_id=session_id, task_id=task_id,
                        report_id=f"merge-{re.sub(r'[^A-Za-z0-9_-]', '-', branch)}", if_gone=if_gone,
                        data={"merge": _merge_fields(facts)})


def _merge_fields(facts: dict[str, Any]) -> dict[str, Any]:
    return {key: facts[key] for key in MERGE_FIELDS if facts.get(key) is not None}


def capped(text: str, room: int = MAX_RESULT_BYTES) -> str:
    """`text`, or as much of its start as fits in `room` bytes of JSON, saying that it was cut."""
    return cut_to(text, room)


def quoted(text: str, limit: int = 160) -> str:
    """A message in one line, without secrets, to say which one is meant."""
    line = " ".join(scrub_secrets(text).split())
    return f'"{line if len(line) <= limit else line[:limit - 3] + "..."}"'


def merge_line(facts: dict[str, Any]) -> str:
    """Whether a request's work was merged, in a sentence; nothing when its flow didn't say."""
    if "merged" not in facts:
        return ""
    branch, worktree = facts.get("branch"), facts.get("worktree")
    if facts.get("queued"):
        return (f"Queued to merge: the work is on branch {branch}, in {worktree}. It's committed there, and isn't merged "
                f"yet: how that goes comes in a report of its own.")
    if facts["merged"]:
        commit = str(facts.get("commit") or "")[:10]
        return f"Merged into {branch}{f' as commit {commit}' if commit else ''}."
    where = " in ".join(part for part in (f"on branch {branch}" if branch else "", str(worktree or "")) if part)
    if where and not branch:
        where = f"in {where}"
    why = capped(scrub_secrets(str(facts.get("why_not_merged") or "no reason was given")).rstrip("."), MAX_REASON_BYTES)
    return f"Not merged: {why}{f'. The work is {where}' if where else ''}."


def evidence_line(facts: dict[str, Any]) -> str:
    """Which tests ran on a request's work and which files it changed, in a line; nothing when its flow didn't say."""
    tests, files, said = facts.get("tests"), facts.get("files"), []
    if isinstance(tests, dict) and tests.get("scope"):
        counts = ", ".join(f"{tests[key]} {key}" for key in ("passed", "failed", "skipped") if tests.get(key) is not None)
        said.append("No tests ran" if tests["scope"] == "none" else
                    f"Tests ({tests['scope']}): {tests.get('status') or 'result not known'}{f' ({counts})' if counts else ''}")
    if isinstance(files, dict) and isinstance(count := files.get("count"), int):
        paths = files.get("paths")
        names = [str(path) for path in paths[:NAMED_FILES]] if isinstance(paths, list) else []
        listed = ", ".join([*names, *([f"{count - len(names)} more"] if count > len(names) else [])]) if names else ""
        said.append(f"{count} file{'' if count == 1 else 's'} changed{f': {listed}' if listed else ''}")
    return f"{'. '.join(said)}." if said else ""


def outside_line(files: list[dict[str, str]]) -> str:
    """The files a request changed that aren't its brief's, in a line; nothing without any."""
    if not files:
        return ""
    names = [one["path"] + (f" (worker {one['owner']}'s)" if one.get("owner") else "") for one in files[:NAMED_FILES]]
    more = [f"{len(files) - NAMED_FILES} more"] if len(files) > NAMED_FILES else []
    return f"Changed outside its own files: {', '.join([*names, *more])}."


def tokens_of(trace: Any) -> dict[str, int]:
    """The tokens all model calls of a request took, its helpers' too: `input`, `cached_input` of it, and `output`."""
    total = {"input": 0, "cached_input": 0, "output": 0}
    for entry in trace if isinstance(trace, list) else []:
        if not isinstance(entry, dict):
            continue
        for turn in entry.get("turns") or []:
            for key in total:
                total[key] += turn.get(f"{key}_tokens") or 0
        for inner in (entry.get("steps") or entry.get("trace"), entry.get("subagents")):
            for key, count in tokens_of(inner).items():
                total[key] += count
    return total if any(total.values()) else {}


def _count(tokens: int) -> str:
    return f"{tokens / 1e6:.1f}M" if tokens >= 999_500 else f"{tokens / 1000:.0f}k" if tokens >= 1000 else str(tokens)


def _spent(done: dict[str, Any], tokens: dict[str, int], covered: bool) -> list[str]:
    """What a request took. Dollars say nothing when a subscription pays or no price is known: then its tokens do."""
    said = [] if done.get("cost") is None else [money(done["cost"]) if done["cost"] else
                                                "$0 (subscription)" if covered else "$0"]
    if tokens and not done.get("cost"):
        cached = f" ({tokens['cached_input'] * 100 // tokens['input']}% cached)" if tokens["cached_input"] and tokens["input"] else ""
        said.append(f"{_count(tokens['input'])} tokens read{cached}, {_count(tokens['output'])} written")
    if done.get("elapsed"):
        said.append(duration(done["elapsed"]))
    if done.get("questions") is not None:
        said.append(f"{done['questions']} question{'' if done['questions'] == 1 else 's'} asked")
    return said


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


def _said_since(notes: list[dict[str, Any]]) -> str:
    """What the task said in turns that weren't reported (jobs.py), in words; nothing without any."""
    return "\n\n".join(["Said since the last report, oldest first:", *(one["answer"] for one in notes)]) if notes else ""


def _outcome(done: dict[str, Any], request: str, after: list[str], job: Job | None = None,
             rounds: list[Round] | None = None, risks: list[str] | None = None,
             notes: list[dict[str, Any]] | None = None, cut: str = "", tokens: dict[str, int] | None = None,
             covered: bool = False) -> tuple[str, dict[str, Any]]:
    """
    An outcome in words, and its `result` and `rounds` as data, from a `task_done` without secrets. The facts come first,
    so a cut answer never hides them, and the earlier answers of the request's `rounds` last, in the room the rest leaves.
    `tokens` is what the request took (tokens_of), and `covered` that a subscription pays for its models.
    """
    status = done.get("status")
    head = {"done": "finished (done)", "error": "failed (error)"}.get(str(status), str(status))
    if job is not None and job.state != "done":
        asks = " with a question" if status == "done" and ends_with_question(str(done.get("result") or "")) else ""
        head = f"request {head}{asks}, but its job is still open"
    spent = _spent(done, tokens or {}, covered)
    stopped = f"Cut short: {CUT_SHORT[cut]}, so work may be left open." if cut else ""
    lines = [line for line in (f"{head}: {quoted(request)}", stopped, merge_line(done), evidence_line(done), " · ".join(spent), *after)
             if line]
    if risks:
        lines += ["Left open:", *(f"- {risk}" for risk in risks)]
    if notes:
        lines += ["", _said_since(notes)]
    result = {key: done[key] for key in ("cost", "elapsed", "questions") if done.get(key) is not None}
    if tokens:
        result["tokens"] = tokens
    if cut:
        result["cut_short"] = cut
    if risks:
        result["risks"] = risks
    said = str(done.get("result") or done.get("error") or "").strip()
    if said:
        left = MAX_OUTCOME_BYTES - json_size("\n".join(lines)) - 200
        said = capped(said, max(0, min(MAX_RESULT_BYTES, left)))
        result["error" if status == "error" else "answer"] = said
        # The agent answers before its flow commits: its "uncommitted" isn't true any more
        since = (done.get("queued") or done.get("merged")) and _SAYS_UNCOMMITTED.search(said)
        lines += ["", *(["(Written before its change was committed. How the work stands now is above.)"] if since else []),
                  "Error:" if status == "error" else "Result:", said]
    elif status == "done":
        lines += ["", "It gave no answer."]
    text = "\n".join(lines)
    before = earlier(rounds or [], str(done.get("result") or ""))
    also, data = told(before, str(status), len(rounds or []), MAX_OUTCOME_BYTES - json_size(text) - 10)
    return (f"{text}\n\n{also}" if also else text), {**({"result": result} if result else {}), **({"rounds": data} if data else {})}


@dataclass(frozen=True)
class _Outcome:
    """One that's to be written to the coordinator's mailbox, under the same id however often that's tried."""
    task: Task
    id: str
    coordinator: str
    session: str
    text: str
    data: dict[str, Any]
    # How many of the task's notes it has, how its job stands, and which job that is (Jobs.report_id)
    notes: int
    job: Job | None
    about: str


class OutcomesMixin(ChatHost):
    """Mixin for TerminalChat: what a request came to, and telling the session this one reports to."""

    # The app is closing, and what it had left was told: a request's thread that ends after that adds nothing
    _outcomes_over = False
    # Outcomes that couldn't be written yet (a full disk), oldest first, and whether the person was told so
    _unsent: tuple[_Outcome, ...] = ()
    _unsent_said = False
    # Those that were written, while the job's note on disk doesn't say so yet, oldest first
    _unnoted: tuple[_Outcome, ...] = ()
    # What couldn't be told as the app closed, for stderr once it's gone: Textual shows nothing printed before that
    _untold_at_close: tuple[str, ...] = ()

    def _noting_merge(self, task: Task, on_event: Callable[[dict[str, Any]], None]) -> Callable[[dict[str, Any]], None]:
        """`on_event`, also keeping what a flow's `merge` event says for the request's `task_done`."""
        def heard(event: dict[str, Any]) -> None:
            if event.get("event") == "merge":
                task.merge = _merge_fields(event)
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
            task.trace = list(getattr(event, "trace", None) or [])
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
            trace, task.trace = task.trace, []
            brief = task.brief      # /new may end it meanwhile
            if not self.reports_to or done is None or request is None:
                return
            # Until it's told, others see the task as running
            task.telling = True
        try:
            job = self._job_of(task, handled=done.get("status") == "done")
            with self._input_lock:
                lost = self._take_lost(task)
                if (job is not None and job.state == "open" == self._job_told(task) and done.get("status") == "done"
                        and is_automatic(request) and not lost and not task.merge and not last_agent_cut(trace)
                        and not ends_with_question(str(done.get("result") or ""))
                        and self._keep_note(task, str(done.get("result") or ""))):
                    # It only went on with its job, and asks nothing: what it said can wait for the next outcome
                    task.more_to_come = False
                    return
                after = [*lost, *self._follows(task, job)]
            if brief is not None and (outside := outside_line(brief.outside)):
                after.insert(0, outside)
            if brief is not None and (limit := brief.stopped):
                after.insert(0, f"Its brief's limit was reached: {brief.now.limit(limit)}. Spent on the brief so far: "
                                f"{money(brief.cost)}, {brief.minutes:.0f} minutes of working time.")
            rounds = self._ask_flow(task, "rounds", trace, read_rounds, "the request's earlier answers")
            risks = self._ask_flow(task, "risks", trace, read_risks, "what the request left open")
            notes = self._notes(task)
            cut = cut_short(rounds, trace) if done.get("status") == "done" else ""
            text, said = _outcome(scrub_value(done), request, after, job, rounds, risks, notes, cut, tokens_of(trace),
                                  not done.get("cost") and on_subscription(self.deployment))
            data = {"status": done.get("status"), **({"merge": _merge_fields(done)} if "merged" in done else {}), **said,
                    **({"brief": brief.outcome()} if brief is not None else {})}
            self._push(task, text, data, job, notes)
        finally:
            task.telling = False

    def _ask_flow(self, task: Task, name: str, trace: list[dict[str, Any]], read: Callable[[Any], list[T]],
                  what: str) -> list[T]:
        """What the flow's function `name` says of a request's run. Without it, `what` is missing, and the chat says so."""
        found, problem = ask_flow(lambda: self._hook(name), trace, read=read) if trace else ([], "")
        if problem:
            _TaskConsole(self, task).print(Text(
                f"  Session {str(self.reports_to)[:8]} was told without {what}: the flow's `{name}` function failed: {problem}",
                style="yellow"))
        return found

    def _keep_note(self, task: Task, answer: str) -> bool:
        """Hold what a turn said for the next outcome. False when it can't be held, so it has to be told now."""
        try:
            return self.reporting is not None and self.reporting.jobs.keep(task, answer)
        except Exception:
            return False        # a full disk, say: the outcome says so if it can't be written either

    def _notes(self, task: Task) -> list[dict[str, Any]]:
        """What the task said in turns that weren't reported, without what an outcome that's still to be written has."""
        try:
            if self.reporting is None:
                return []
            jobs = self.reporting.jobs
            with self._input_lock:
                return self._not_in_outcomes(task, jobs.notes(task))
        except Exception as exc:
            _TaskConsole(self, task).print(Text(f"  What task #{task.id} said meanwhile can't be read: {exc}", style="yellow"))
            return []

    def _not_in_outcomes(self, task: Task, notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The notes that no outcome has which is still to be written or noted (caller holds _input_lock)."""
        has = [note for one in (*self._unnoted, *self._unsent) if one.task is task for note in one.data.get("notes") or []]
        return [note for note in notes if note not in has]

    def _follows(self, task: Task, job: Job | None) -> list[str]:
        """What the task does next, and how its job stands, a line each (caller holds _input_lock)."""
        follows = self._what_follows(task)
        if job is None:
            return [follows]
        # "Idle" is about the request, and what else goes on is in the job's line
        return [*([follows] if job.state == "done" or task.queued else []), job.line()]

    def _job_of(self, task: Task, handled: bool) -> Job | None:
        """The job the task coordinates, as its request ends. `handled`: the reports the request was given are read."""
        if self.reporting is None:
            return None
        try:
            return self.reporting.job_at_end(task, handled)
        except Exception as exc:
            # A full disk or the flow's own function, say: the outcome matters more
            _TaskConsole(self, task).print(Text(f"  How the job of task #{task.id} stands isn't known: {exc}", style="yellow"))
            return None

    def _job_told(self, task: Task) -> str:
        return self.reporting.jobs.told(task) if self.reporting is not None else ""

    def _push_job(self, task: Task, job: Job) -> bool:
        """Tell the coordinator how a job stands that changed without a request. False when that couldn't be written."""
        with self._input_lock:
            if busy(self, task) or task.queued:
                return False        # a request began meanwhile, and tells it itself
        if self._unsent or self._unnoted:
            # One of them may tell it: the next look at the job shows whether this is still news
            self.push_unsent()
            return False
        return self._push(task, job.line(), {}, job, again=False)

    def _push_job_left(self, coordinator: str, session: str, task: Task, job: Job, notes: list[dict[str, Any]],
                       conversation: str = "") -> bool:
        """
        The session `session` closes, or this chat leaves it: tell its coordinator that a job of it isn't done, and what
        the task said that wasn't reported (`notes`: the chat's `reporting` is gone by now). False when it couldn't be
        written and nothing here tries it again: the job's note has to stay, for when the session is resumed.
        """
        closing = self._outcomes_over
        if not closing:
            with self._input_lock:
                notes = self._not_in_outcomes(task, notes)
        said, data = f"\n\n{_said_since(notes)}" if notes else "", {"job": job.data(), **({"notes": notes} if notes else {})}
        text = job.line() + said
        if job.state != "done":
            text = ("The session closed, or turned to another conversation, while its job was open. Its workers' reports wait "
                    f"for it until it's back (--resume {conversation or session}).\nThen: {text}")
            data = {"status": "closed", **data}
        if not closing:
            # About no job: its note goes now
            self._send(_Outcome(task, f"outcome-{uuid.uuid4().hex}", coordinator, session, text, data, 0, None, ""))
            return True
        problem = push_outcome(coordinator, text, session_id=session, task_id=task.id, data=data)
        if problem:
            self._untold_at_close = (*self._untold_at_close, (
                f"session {coordinator[:8]} couldn't be told how the job of task #{task.id} stands. It's kept for when this "
                f"session is resumed (--resume {conversation or session}): {problem}"))
        return problem is None

    def _idle_notice(self, task: Task) -> list[str] | None:
        """
        What to tell the coordinator once a task has run all it had, or None (caller holds _input_lock): that it's
        idle, when the last outcome said more would follow, and which queued messages never ran (`_push_idle` sends it).
        """
        if not self.reports_to:
            return None
        lost = self._take_lost(task)
        if not lost and (not task.more_to_come or (task.queued and task.status != "stopped")):
            return None
        return lost

    def _push_idle(self, task: Task, lost: list[str]) -> None:
        job = self._job_of(task, handled=True)
        with self._input_lock:
            text = "\n".join([*lost, *self._follows(task, job)])
        self._push(task, text, {}, job)

    def _tell_dismissed(self, task: Task) -> None:
        """The task is gone: tell the coordinator about messages that were still queued in it, and what it said last."""
        with self._input_lock:
            unrun, task.sent = task.sent, []
        if unrun or self._notes(task):
            self._push(task, "\n".join(["The task was dismissed."] if not unrun else
                                       [f"The queued message {quoted(one)} won't run: its task was dismissed."
                                        for one in unrun]))

    def _tell_closing(self) -> None:
        """
        The session is closing: tell the coordinator what it leaves unfinished, and which of it goes on by itself when the
        session is back, so that it isn't sent again. Queued merges stop, and tell it too.
        """
        left, back = [], f"when the session is resumed (--resume {self.conversation}): don't send it again"
        merge_queue.close()
        with self._input_lock:
            for task in self.tasks.tasks.values():
                lines = [f"The session closed while this ran: {quoted(task.untold)}"] if task.untold is not None else []
                # Not a command: that isn't repeated
                if task.untold is not None and task.handling and not task.untold.startswith("/"):
                    lines = [f"{lines[0]}. It goes on {back}."]
                lines += [f"The queued message {quoted(one)} " + (f"is kept, and runs {back}." if self.sent.waits(one) else
                                                                  "didn't run: the session closed.") for one in task.sent]
                task.sent, task.untold = [], None
                if lines:
                    left.append((task, "\n".join(lines)))
        for task, text in left:
            self._push(task, text)
        problem = self.push_unsent()
        self._outcomes_over = True
        if problem:
            self._untold_at_close = (*self._untold_at_close, (
                f"reports to session {self._unsent[0].coordinator[:8]} that couldn't be written before this session closed are "
                f"lost ({len(self._unsent)}): {problem}"))

    def _push(self, task: Task, text: str, data: dict[str, Any] | None = None, job: Job | None = None,
              notes: list[dict[str, Any]] | None = None, again: bool = True) -> bool:
        """
        Tell the coordinator `text`, how the task's job stands, and what the task said in turns that weren't reported:
        `notes`, when `text` has them already. False when it couldn't be written: it's tried again, unless the caller
        does that itself (`again`).
        """
        if not self.reports_to or self._outcomes_over:
            return False
        if notes is None and (notes := self._notes(task)):
            text = f"{text}\n\n{_said_since(notes)}"
        about = self.reporting.jobs.report_id(task) if self.reporting is not None and (notes or job is not None) else ""
        with self._input_lock:
            its_end = about and job is not None and job.state == "done" and all(one.id != about for one in self._unsent)
            outcome = _Outcome(
                task, about if its_end else f"outcome-{uuid.uuid4().hex}", self.reports_to, self.session_id,
                capped(scrub_secrets(text), MAX_OUTCOME_BYTES),
                {**(data or {}), **({"notes": notes} if notes else {}), **({"job": job.data()} if job is not None else {})},
                len(notes), job, about)
        return self._send(outcome, again)

    def _send(self, outcome: _Outcome, again: bool = True) -> bool:
        """Write an outcome behind those that wait. False when it couldn't be, and it waits too with `again`."""
        with self._input_lock:
            self._unsent = (*self._unsent, outcome)
            problem, line = self._write_unsent()
            if problem and not again:
                self._unsent = tuple(one for one in self._unsent if one is not outcome)
        if line:
            _TaskConsole(self, outcome.task).print(Text(line, style="yellow"))
        return problem is None

    def push_unsent(self) -> str | None:
        """Try the outcomes that couldn't be written again. Why one still can't, or None."""
        problem, line = self._write_unsent()
        if line:
            self.console.print(Text(line, style="yellow"))
        return problem

    def _write_unsent(self) -> tuple[str | None, str]:
        """
        Write the outcomes that wait for it, in order, up to one that can't be: why, and what to tell the person of it, ""
        when they know (to print without _input_lock).
        """
        with self._input_lock:
            self._note_told()
            while self._unsent:
                one = self._unsent[0]
                if problem := push_outcome(one.coordinator, one.text, session_id=one.session, task_id=one.task.id,
                                           report_id=one.id, data=one.data):
                    said, self._unsent_said = self._unsent_said, True
                    return problem, "" if said else (f"  Session {one.coordinator[:8]}, which this one reports to, wasn't "
                                                     f"told yet, and it's tried again: {problem}")
                self._unsent, self._unsent_said = self._unsent[1:], False
                self._unnoted = (*self._unnoted, one)
                self._note_told()
        return None, ""

    def _note_told(self) -> None:
        """
        Note on disk what the outcomes that were written told (caller holds _input_lock). In order, since the notes are
        counted from the oldest: one that can't be noted is tried again, and isn't written to the coordinator again.
        """
        jobs = self.reporting.jobs if self.reporting is not None else None
        while self._unnoted:
            one = self._unnoted[0]
            try:
                # Not when /new or /sessions ended that job meanwhile: the notes there are another one's
                if jobs is not None and one.about and jobs.report_id(one.task) == one.about:
                    if one.notes:
                        jobs.notes_told(one.task, one.notes)
                        self._unnoted = (replace(one, notes=0), *self._unnoted[1:])
                    if one.job is not None:
                        jobs.was_told(one.task, one.job)
            except OSError:
                return
            self._unnoted = self._unnoted[1:]
