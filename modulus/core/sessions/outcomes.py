# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Telling a coordinator what became of work in a session that reports to it, and the words for that: whether the work was
merged, its tests and files, and what still runs in the background. The chat tells how a request ended
(modulus/terminal/sessions/outcomes.py). A merge that goes on after its request (modulus/core/git/merge_queue.py) has a
report of its own, `push_merge`.

Secrets are taken out before anything is cut: half a key isn't recognized any more.

`push_outcome` is the only place that knows how an outcome reaches the coordinator: through its mailbox (reports.py), so one
that's closed or restarting gets it when it's back.
"""

from __future__ import annotations

import contextlib
import re
import uuid
from pathlib import Path
from typing import Any

from modulus.core.crash import scrub_secrets, scrub_value
from modulus.core.sessions import reports
from modulus.core.sessions.protocol import OUTCOME
from modulus.core.text import cut_to, one_line

# What a flow's `merge` event says of a request's work, passed on in `task_done`
MERGE_FIELDS = ("merged", "queued", "commit", "branch", "worktree", "why_not_merged", "tests", "files")
# How many of the changed files the text names
NAMED_FILES = 3
# The room for a whole message, whose reasons and queued messages have no limit of their own, in bytes as JSON
MAX_OUTCOME_BYTES = 30 * 1024
# For why work wasn't merged, which comes before how the job stands: that must not be what's cut
MAX_REASON_BYTES = 4 * 1024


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
    return push_outcome(coordinator, cut_to(scrub_secrets(text), MAX_OUTCOME_BYTES), session_id=session_id, task_id=task_id,
                        report_id=f"merge-{re.sub(r'[^A-Za-z0-9_-]', '-', branch)}", if_gone=if_gone,
                        data={"merge": merge_fields(facts)})


def merge_fields(facts: dict[str, Any]) -> dict[str, Any]:
    return {key: facts[key] for key in MERGE_FIELDS if facts.get(key) is not None}


def quoted(text: str, limit: int = 160) -> str:
    """A message in one line, without secrets, to say which one is meant."""
    return f'"{one_line(scrub_secrets(text), limit)}"'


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
    why = cut_to(scrub_secrets(str(facts.get("why_not_merged") or "no reason was given")).rstrip("."), MAX_REASON_BYTES)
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


def background_text(shells: int | None, monitors: int | None) -> str:
    """What runs in the background, for the bar: `· 1 shell · 2 monitors`, and nothing when nothing does."""
    counted = ((shells or 0, "shell"), (monitors or 0, "monitor"))
    return " ".join(f"· {n} {noun}{'' if n == 1 else 's'}" for n, noun in counted if n)
