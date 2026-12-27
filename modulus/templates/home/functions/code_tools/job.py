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
import time
from pathlib import Path
from typing import Annotated, Any

from code_tools import files, meta, minor_edits
from code_tools.state import _clip_middle, in_session_folder, save_todos, workspace
from modulus.core.resources.inbox import is_automatic
from modulus.core.resources.tool import function

# In the home project, kept as long as nothing touches it for this long
JOBS = Path(".modulus") / "jobs"
KEPT_SECONDS = 30 * 24 * 3600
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


def _file(session: str | None, root: Path | str = ".") -> Path | None:
    name = re.sub(r"[^\w.-]", "_", str(session or ""))
    return Path(root) / JOBS / f"{name}.json" if name else None


def _read(file: Path | None) -> dict[str, Any]:
    """The job in a file: {"asked": [{"request", "task"}], "plan": [...], "decisions": [...]}, empty without one."""
    try:
        found = json.loads(file.read_text(encoding="utf-8")) if file is not None else {}
    except (OSError, ValueError):
        found = {}
    found = found if isinstance(found, dict) else {}
    return {key: found[key] if isinstance(found.get(key), list) else [] for key in ("asked", "plan", "decisions")}


def _write(file: Path, job: dict[str, Any]) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    temporary = file.with_suffix(".tmp")
    temporary.write_text(json.dumps(job), encoding="utf-8")
    temporary.replace(file)


def _current() -> Path | None:
    """The file of the conversation whose request is running here."""
    from modulus.core.resources.agent import current_request

    request = current_request()
    return _file(request.session_id) if request is not None else None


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
    file = _file(getattr(ctx, "session_id", None), ctx.root)
    if file is None:
        return
    request = (getattr(ctx, "request", "") or "").strip()
    # A wake-up can lead to a job too, but what a program wrote isn't the person's words
    entry = {"request": "" if is_automatic(request) else request, "task": task.strip()}
    with _lock:
        job = _read(file)
        if _under_way(job) or (job["asked"] and not replace):
            if entry not in job["asked"][-1:]:
                job["asked"].append(entry)
            job["asked"] = job["asked"][:1] + job["asked"][1:][-ADDED_KEPT:]
        else:
            job = {"asked": [entry], "plan": [], "decisions": []}
        try:
            _write(file, job)
            for old in file.parent.glob("*.json"):
                if time.time() - old.stat().st_mtime > KEPT_SECONDS:
                    old.unlink(missing_ok=True)
        except OSError:
            pass    # the coordinator still gets the task, as its message


@function("Write the plan of your job: the whole list each time, one item per part. Mark each item \"[ ] \" to do, "
          "\"[>] \" in progress (several can be, one per worker), or \"[x] \" done. It stays in your view for the whole job, however many "
          "reports come in, so say in each item who has it and which files it owns, and keep it current.")
def write_plan(items: Annotated[list[str], "Every item, like \"[x] Parser (worker 3f2a, core/parser.py)\", "
                                           "\"[ ] Docs for the new setting\""]) -> str:
    from modulus.core.resources.agent import report_current_step

    plan, now = [], []
    for item in items:
        match = meta.TODO_LINE.match(item)
        if not match:
            raise ValueError(f"start each item with [ ], [>] or [x]: {item!r}")
        mark, text = match.group(1).lower(), match.group(2).strip()
        plan.append(f"[{mark}] {text}")
        if mark == ">":
            now.append(text)
    # Also the workspace's todo list, where the first agent sees how the job is going
    save_todos(workspace(), plan)
    file = _current()
    if file is not None:
        with _lock:
            _write(file, {**_read(file), "plan": plan})
    report_current_step("; ".join(now) or None)
    done = sum(item.startswith("[x]") for item in plan)
    return "\n".join([f"{done}/{len(plan)} done", *plan])


@function("Record a decision about your job, so it stays in your view when the conversation it was made in no longer does: "
          "what the person chose or ruled out, how parts fit together, what you told a worker that others must match. "
          "Record it as soon as it's made. Not progress, which belongs in the plan.")
def record_decision(decision: Annotated[str, "The decision and why, in a sentence or two"],
                    new_job: Annotated[bool, "True when the person's latest request is a different job, not more of the "
                                             "one in your view: the earlier requests, decisions and plan are dropped"]
                    = False) -> str:
    text = " ".join((decision or "").split())
    if not text:
        raise ValueError("say what was decided")
    if len(text) > DECISION_CHARS:
        raise ValueError(f"say it in at most {DECISION_CHARS} characters, and keep the details in your session folder")
    file = _current()
    if file is None:
        raise ValueError("there's no conversation to keep it for: write it in your answer")
    with _lock:
        job = _read(file)
        # With one request there's no earlier job to drop: its decisions are this one's
        dropped = job["asked"][:-1] if new_job else []
        if dropped:
            job = {"asked": job["asked"][-1:], "plan": [], "decisions": []}
        if text not in job["decisions"]:
            job["decisions"].append(text)
        _write(file, job)
    said = f"Recorded ({len(job['decisions'])} for this job)"
    if dropped:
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
        parts.append(f"The person's words:\n\n{_clip_middle(entry['request'], request_chars)}")
    if entry.get("task"):
        parts.append(f"As it was handed to you:\n\n{_clip_middle(entry['task'], task_chars)}")
    return "\n\n".join(parts)


def job_environment() -> str:
    """The coordinator's `context`: where it works, then the job it's on."""
    parts = [meta.environment()]
    asked = _read(_current())["asked"]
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
        return meta.now()
    # Its own plan instead of the workspace's todo list, which another chat in this checkout may have written
    parts = [meta.now(with_todos=False)]
    job = _read(file)
    plan = [str(item) for item in job["plan"]]
    if plan:
        if sum(map(len, plan)) > PLAN_CHARS:
            left = [item for item in plan if not item.startswith("[x]")]
            plan = [f"({len(plan) - len(left)} finished items left out)", *left]
        parts.append("## Your plan for the job\n\n" + _clip_middle("\n".join(plan), PLAN_CHARS))
    decisions, left_out = _newest([f"- {text}" for text in job["decisions"]], DECISIONS_CHARS)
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
        return files._replace(before, path, old, new, replace_all)[0]
    return minor_edits.make(path, commit_subject, updated, lambda: files.edit_file(path, old, new, replace_all))
