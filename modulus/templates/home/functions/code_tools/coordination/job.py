# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
The coordinator's job, kept in its view (agents/coordinator.toml): what the person asked in their own words, the task as
it was handed over, the plan and the decisions made. Workers' reports fill the conversation, whose oldest turns drop
out of what an agent is sent, so the job is kept apart from it: one file per conversation in the home project, which
also outlives a restart.

What the job is goes in the system prompt (`job_environment`), because it stays the same from one report to the next
and the provider's prompt cache keeps working. The plan and the decisions change, so they go with each message
(`job_now`).

Also here: the coordinator's own file tools, which write to its session folder and make the minor edits minor_edits.py
allows. It works in the checkout that its workers' merges land in, and an uncommitted change there gets in their way.
"""

import json
import os
import re
import threading
from pathlib import Path
from typing import Annotated, Any

from code_tools import kept_plan
from code_tools.conversation_files import conversation_file, drop_old, read_kept
from code_tools.coordination import minor_edits
from code_tools.editing import files
from code_tools.environment import environment, now
from code_tools.state import in_session_folder, workspace
from code_tools.todos import TODO_LINE, save_todos
from modulus.core.resources.inbox import is_automatic
from modulus.core.resources.tool import function
from modulus.core.state.files import write_atomic
from modulus.core.text import clip_middle

# In the home project, kept as long as nothing touches it for this long
JOBS = Path(".modulus") / "jobs"
# The most of each part the coordinator is sent again with every request, in characters: the first two hold for the
# request that began the job and for the newest one, the third for all of those in between
REQUEST_CHARS = 8000
TASK_CHARS = 6000
ADDED_CHARS = 6000
PLAN_CHARS = 5000
DECISIONS_CHARS = 5000
DECISION_CHARS = 500
# How many requests a job keeps on disk: the first, and the newest of what was added to it
ADDED_KEPT = 20

_lock = threading.RLock()


def job_file(session: str | None, root: Path | str = ".") -> Path | None:
    return conversation_file(Path(root) / JOBS, session)


def read_job(file: Path | None) -> dict[str, Any]:
    """
    The job in a file: {"asked": [{"request", "task"}], "plan": [...], "decisions": [...], "last_decision": n}, empty
    without one. `last_decision` is the highest number a decision had, 0 when an older version wrote the file.
    """
    found = read_kept(file)
    last = found.get("last_decision")
    return {**{key: found[key] if isinstance(found.get(key), list) else [] for key in ("asked", "plan", "decisions")},
            "last_decision": last if isinstance(last, int) else 0}


def _write(file: Path, job: dict[str, Any]) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(file, json.dumps(job))


def _current() -> Path | None:
    """The file of the conversation whose request is running here."""
    from modulus.core.resources.agent import current_request

    request = current_request()
    return job_file(request.session_id) if request is not None else None


def _under_way(job: dict[str, Any]) -> bool:
    """Whether there's a job with parts left, or one whose plan isn't written yet."""
    return bool(job["asked"] or job["plan"]) and (
        not job["plan"] or any(not str(item).startswith("[x]") for item in job["plan"]))


def begin(ctx, task: str = "", replace: bool = True) -> None:
    """
    Keep a job that was handed to the coordinator: the person's request as they wrote it, and the task. It replaces
    the conversation's last one when that one's plan is done. Until then it's added to it, because a question or a
    correction about work that's under way is handed over the same way. Only the coordinator can tell those from a
    new job, and says so with record_decision(new_job=true).

    With replace=False it's always added: a message that went straight to the coordinator, without a task, is about the
    job that sent it there, whose workers may still be open when its plan is done.
    """
    file = job_file(getattr(ctx, "session_id", None), ctx.root)
    if file is None:
        return
    request = (getattr(ctx, "request", "") or "").strip()
    # A wake-up can lead to a job too, but what a program wrote isn't the person's words
    entry = {"request": "" if is_automatic(request) else request, "task": task.strip()}
    with _lock:
        job = read_job(file)
        if _under_way(job) or (job["asked"] and not replace):
            if entry not in job["asked"][-1:]:
                job["asked"].append(entry)
            job["asked"] = job["asked"][:1] + job["asked"][1:][-ADDED_KEPT:]
        else:
            job = {"asked": [entry], "plan": [], "decisions": [], "last_decision": 0}
        try:
            _write(file, job)
            drop_old(file.parent)
        except OSError:
            pass    # the coordinator still gets the task, as its message


def current_plan(session: str) -> dict[str, Any]:
    """
    The plan the chat shows for a conversation (`plan` in its terminal node): the coordinator's for its job, or the
    coder's (kept_plan.py), whichever has steps left. With both done it's the job's, which stays until the job is replaced.
    """
    job = {"items": kept_plan.as_items([str(item) for item in read_job(job_file(session))["plan"]]), "text": ""}
    coders = kept_plan.read_plan(session)
    if kept_plan.unfinished(job) or (job["items"] and not kept_plan.unfinished(coders)):
        return job
    return coders


def _plan_item(item: str, before: str = "") -> str:
    """An item as the plan keeps it. With `before`, the item it takes the place of, a mark alone changes only the mark."""
    item = re.sub(r"^\s*\d+\.\s+(?=\[)", "", item)      # its number in the view, copied along
    if before and (mark := re.fullmatch(r"\s*\[( |>|x|X)\]\s*", item)):
        return f"[{mark.group(1).lower()}] {before[4:]}"
    match = TODO_LINE.match(item)
    if not match:
        raise ValueError(f"start each item with [ ], [>] or [x]: {item!r}")
    return f"[{match.group(1).lower()}] {match.group(2).strip()}"


def _numbered_plan(plan: list[str]) -> list[str]:
    return [f"{n}. {item}" for n, item in enumerate(plan, 1)]


@function("Write the plan of your job, one item per part: the whole list with `items`, or one item by its number in your view "
          "with `change` and `to`, `add` or `remove`, which is cheaper once there is a plan. Mark each item \"[ ] \" to do, "
          "\"[>] \" in progress (several can be, one per worker), or \"[x] \" done. What's left of it stays in your view for the whole job, however many "
          "reports come in (finished items are only counted there), so say in each item who has it and which files it owns, and keep it current.")
def write_plan(items: Annotated[list[str] | None, "The whole plan: every item, like \"[x] Parser (worker 3f2a, core/parser.py)\", "
                                                  "\"[ ] Docs for the new setting\""] = None,
               change: Annotated[int, "The number of the one item to change, with `to`"] = 0,
               to: Annotated[str, "What that item says now, or only its new mark, like \"[x]\""] = "",
               add: Annotated[str, "One item to add at the end"] = "",
               remove: Annotated[int, "The number of the one item to take out. The items after it move up a number: "
                                       "to take out several, begin with the highest"] = 0) -> str:
    from modulus.core.resources.agent import report_current_step, report_plan

    if not items and (change or add or remove):
        items = None        # some models fill in every argument
    if sum((items is not None, bool(change), bool(add), bool(remove))) != 1:
        raise ValueError("give one of these: items (the whole plan), change with to, add, or remove")
    if bool(change) != bool(to.strip()):
        raise ValueError("change and to go together: the item's number, and what it says now")
    file = _current()
    if file is None and items is None:
        raise ValueError("there's no conversation that a plan is kept for: write the whole plan with items")
    with _lock:
        job = read_job(file)
        plan = [str(item) for item in job["plan"]] if items is None else [_plan_item(item) for item in items]
        if (change or remove) and not 1 <= (change or remove) <= len(plan):
            raise ValueError(f"the plan has no item {change or remove}: it has {len(plan)}")
        if change:
            plan[change - 1] = _plan_item(to, plan[change - 1])
        elif add:
            plan.append(_plan_item(add))
        elif remove:
            del plan[remove - 1]
        if file is not None:
            _write(file, {**job, "plan": plan})
        # Also the workspace's todo list, where the first agent sees how the job is going
        save_todos(workspace(), plan)
    report_current_step("; ".join(item[4:] for item in plan if item.startswith("[>]")) or None)
    report_plan(kept_plan.as_items(plan))
    done = sum(item.startswith("[x]") for item in plan)
    shown = _numbered_plan(plan)
    if change or add:
        shown = [shown[change - 1]]     # the others are as they were (for an added one: the last)
    return "\n".join([f"{done}/{len(plan)} done", *shown])


def _numbered(decisions: list[Any]) -> dict[int, str]:
    """
    A job's decisions by number, the newest last. Each is kept as "3. text", so its number stays when another is dropped
    and an older version still shows it. One without a number, from such a version, gets the next.
    """
    found: dict[int, str] = {}
    for entry in decisions:
        match = re.match(r"(\d+)\. (.+)", str(entry), re.DOTALL)
        if match and int(match.group(1)) not in found:
            found[int(match.group(1))] = match.group(2)
        else:
            found[max(found, default=0) + 1] = str(entry)
    return found


@function("Record a decision about your job, so it stays in your view when the conversation it was made in no longer does: "
          "what the person chose or ruled out, how parts fit together, what you told a worker that others must match. "
          "Record it as soon as it's made. Not progress, which belongs in the plan. When it changes an earlier one, say which with "
          "`replaces`, and `drop` one that no longer holds: your view has only what still does.")
def record_decision(decision: Annotated[str, "The decision and why, in a sentence or two (empty when you only drop one)"] = "",
                    new_job: Annotated[bool, "True when the person's latest request is a different job, not more of the "
                                             "one in your view: the earlier requests, decisions and plan are dropped"]
                    = False,
                    replaces: Annotated[int, "The number of the decision this one takes the place of"] = 0,
                    drop: Annotated[int, "The number of a decision that no longer holds"] = 0) -> str:
    text = " ".join((decision or "").split())
    if not text and (not drop or replaces or new_job):
        raise ValueError("say what was decided")
    if new_job and (replaces or drop):
        raise ValueError("new_job drops all earlier decisions: leave out replaces and drop")
    if len(text) > DECISION_CHARS:
        raise ValueError(f"say it in at most {DECISION_CHARS} characters, and keep the details in your session folder")
    file = _current()
    if file is None:
        raise ValueError("there's no conversation to keep it for: write it in your answer")
    with _lock:
        job = read_job(file)
        # With one request there's no earlier job to drop: its decisions are this one's
        dropped = job["asked"][:-1] if new_job else []
        if dropped:
            job = {"asked": job["asked"][-1:], "plan": [], "decisions": [], "last_decision": 0}
        decisions = _numbered(job["decisions"])
        for number in (replaces, drop):
            if number and number not in decisions:
                raise ValueError(f"there's no decision {number}: the job has {', '.join(map(str, sorted(decisions))) or 'none'}")
        # A dropped one's number isn't used again: the conversation or a worker's brief may still name it
        last = max([job["last_decision"], *decisions])
        for number in {replaces, drop} - {0}:
            del decisions[number]
        if text and text not in decisions.values():
            decisions[replaces or last + 1] = text
        _write(file, {**job, "decisions": [f"{number}. {one}" for number, one in decisions.items()],
                      "last_decision": max([last, *decisions])})
    number = next((n for n, one in decisions.items() if one == text), 0)
    said = (f"Recorded as decision {number}" if text else f"Dropped decision {drop}") + f" ({len(decisions)} for this job)"
    if dropped:
        from modulus.core.resources.agent import report_plan
        report_plan([])
        gone = "\n".join(f"- {' '.join((entry.get('request') or entry.get('task') or '').split())[:200]}" for entry in dropped)
        said += (". Write the new job's plan with todo_write now. No longer in your view (record what still counts as a "
                 f"decision):\n{gone}")
    return said


def _newest(entries: list[str], limit: int) -> tuple[list[str], int]:
    """The newest entries that fit in `limit` characters (at least one), and how many older ones were left out."""
    kept: list[str] = []
    size = 0
    for entry in reversed(entries):
        size += len(entry)
        if kept and size > limit:
            break
        kept.insert(0, entry)
    return kept, len(entries) - len(kept)


def _asked(entry: dict[str, str], request_chars: int, task_chars: int) -> str:
    parts = []
    if entry.get("request"):
        parts.append(f"The person's words:\n\n{clip_middle(entry['request'], request_chars)}")
    if entry.get("task"):
        parts.append(f"As it was handed to you:\n\n{clip_middle(entry['task'], task_chars)}")
    return "\n\n".join(parts)


def job_environment() -> str:
    """The coordinator's `context`: where it works, then the job it's on."""
    parts = [environment()]
    asked = read_job(_current())["asked"]
    if asked:
        parts.append("## Your job\n\nKept here until the job is replaced, however long the conversation gets.\n\n"
                     + _asked(asked[0], REQUEST_CHARS, TASK_CHARS))
        if asked[1:]:
            between, left_out = _newest([_asked(entry, ADDED_CHARS // 4, ADDED_CHARS // 4) for entry in asked[1:-1]],
                                        ADDED_CHARS)
            parts.append("### Handed to you since, while the job was under way"
                         + (f" (without the {left_out} oldest)" if left_out else ""))
            parts += [*between, _asked(asked[-1], REQUEST_CHARS, TASK_CHARS)]
    return "\n\n".join(parts)


def job_now() -> str:
    """The coordinator's `turn_context`: the workspace right now, then the job's plan and decisions."""
    file = _current()
    if file is None:
        return now()
    # Its own plan instead of the workspace's todo list, which another chat in this checkout may have written
    parts = [now(with_todos=False)]
    job = read_job(file)
    items = [str(item) for item in job["plan"]]
    plan = _numbered_plan(items)
    if plan:
        # The items that are left keep their numbers, which write_plan takes
        left = [line for line, item in zip(plan, items) if not item.startswith("[x]")]
        done = len(plan) - len(left)
        if not left:
            plan = [f"(all done: {done} finished item{'s' * (done != 1)} left out)"]
        elif done:
            plan = [f"({done} finished item{'s' * (done != 1)} left out)", *left]
        parts.append("## Your plan for the job\n\n" + clip_middle("\n".join(plan), PLAN_CHARS))
    decisions, left_out = _newest([f"{number}. {text}" for number, text in _numbered(job["decisions"]).items()],
                                  DECISIONS_CHARS)
    if decisions:
        parts.append("## Decisions made for the job"
                     + (f" (without the {left_out} oldest)" if left_out else "") + "\n\n" + "\n".join(decisions))
    return "\n\n".join(part for part in parts if part)


def _own(path: str) -> bool:
    """Whether a path is in the coordinator's session folder."""
    return in_session_folder((workspace() / os.path.expanduser(path)).resolve())


OWN_FILE = "File in your session folder, as an absolute path, or one in the workspace that takes a minor edit"
SUBJECT = ("For a file in git: the commit's subject, which says what changed, in the repository's style. The edit is "
           "committed at once")
MINOR = (f"In the repository it makes minor edits only: documentation, the project's version, and Markdown notes git "
         f"ignores, at most {minor_edits.MAX_LINES} lines of a file in git, committed at once with commit_subject. Any "
         f"other change goes to a worker.")


@function("Create a file in your session folder (briefs, notes, a log), or replace all of an existing one (read it first). "
          + MINOR)
def write_own_file(path: Annotated[str, OWN_FILE],
                   content: Annotated[str, "The file's complete contents"],
                   commit_subject: Annotated[str, SUBJECT] = "") -> str:
    if _own(path):
        return files.write_file(path, content)
    return minor_edits.make(path, commit_subject, lambda _before: content, lambda: files.write_file(path, content))


@function("Change part of a file in your session folder: replace the exact text `old` with `new`. `old` must appear exactly "
          "once, unless replace_all is true. " + MINOR)
def edit_own_file(path: Annotated[str, OWN_FILE],
                  old: Annotated[str, "Exact text to replace, copied from the file"],
                  new: Annotated[str, "Text to put in its place (can be empty to delete)"],
                  replace_all: Annotated[bool, "Replace every occurrence instead of exactly one"] = False,
                  commit_subject: Annotated[str, SUBJECT] = "") -> str:
    if _own(path):
        return files.edit_file(path, old, new, replace_all)

    def updated(before: str | None) -> str:
        if before is None:
            raise ValueError(f"{path} doesn't exist: create it with write_file")
        return files.apply_edit(before, path, old, new, replace_all)[0]
    return minor_edits.make(path, commit_subject, updated, lambda: files.edit_file(path, old, new, replace_all))
