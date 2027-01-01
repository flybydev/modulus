# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What is told of a request's change afterwards: the answer of each of its rounds, and what became of its merge.
"""

import re
from collections.abc import Iterable
from typing import Any

from code_tools.git import last_change
from code_tools.state import baselines, is_git, loads_dict, run_program, workspace


def current_branch() -> str:
    return run_program(["git", "branch", "--show-current"], 10)[1].strip() if is_git() else ""


def keep_change(ctx, facts: dict, output: str = "") -> None:
    """Keep the request's change for questions about it, with `output`, what the step that's running found of it."""
    if str(facts.get("why_not_merged") or "").startswith(NOTHING_CHANGED):
        return      # an answer without a change: the last change is still an earlier one
    steps = [*(getattr(ctx, "trace", None) or []), {"step": getattr(ctx, "step", ""), "output": output}]
    last_change.keep(ctx, rounds(steps), facts)


def coding_steps(trace: list[dict]) -> list[dict]:
    """The steps of the last run of the coding flow (flows/coding.toml) in a run's trace, wherever it's nested."""
    if any(step.get("step") == "route" for step in trace):
        return trace
    for entry in reversed(trace):
        steps = coding_steps(entry.get("steps") or entry.get("trace") or [])
        if steps:
            return steps
    return []


def _sent_back(step: dict) -> str:
    """Why a step of the coding flow sent the change back to its agent, "" when it didn't."""
    name, data = str(step.get("step") or ""), loads_dict(step.get("output"))
    verdict = data.get("verdict")
    said = next((line for line in str(data.get("summary") or "").splitlines() if line.strip()), "")
    if name == "review" and verdict == "revise":
        count = len(data.get("problems") or [])
        return f"the review asked for changes ({count} problem{'' if count == 1 else 's'})"
    if name in ("check", "check_quick"):
        if data.get("cut_short"):
            return said
        if verdict == "fix":
            return f"the checks failed: {said}" if said else "the checks failed"
        if verdict == "again":
            if data.get("untested") and data.get("passed") and not data.get("test_changes"):
                return "no test came with the change"
            return "the check found weakened tests" if data.get("test_changes") else f"the checks failed: {said}".removesuffix(": ")
    if name in ("merge", "merge_quick") and verdict == "fix":
        return f"{said[:1].lower()}{said[1:]}" if data.get("command") == "merge approval" else f"it couldn't be merged: {said}"
    if name == "give_up" and verdict == "continue":
        return "the person had it go on"
    return ""


def rounds(trace: list[dict]) -> list[dict[str, str]]:
    """
    The chat's `rounds` function: what the quick and the lead agent answered in each round of a request, oldest first,
    and why it went back to work after it. Those whose work is in a commit already too (unlike _lead_rounds).
    """
    found: list[dict[str, str]] = []
    for step in coding_steps(trace):
        output = step.get("output")
        if step.get("step") in ("quick", "lead"):
            if isinstance(output, str) and output.strip() and not re.match(r"\s*ESCALATE:", output):
                found.append({"answer": output.strip(), "why": "",
                              **({"cut_short": step["cut_short"]} if step.get("cut_short") else {})})
        elif found:
            why = _sent_back(step)
            if why and (step.get("step") != "give_up" or not found[-1]["why"]):
                found[-1]["why"] = why
    return found


NOTHING_CHANGED = "nothing changed"


def not_merged(why: str, branch: str | None = None, worktree: str | None = None) -> dict:
    """What the `merge` event says of work that didn't land on the origin branch: why, and where it is."""
    return {"merged": False, "why_not_merged": why, **({"branch": branch} if branch else {}),
            **({"worktree": worktree} if worktree else {})}


# How many of a change's files the `merge` event names
PROOF_FILES = 50


def merge_proof(files: Iterable[str]) -> dict[str, Any]:
    """
    What the `merge` event says of a change besides what became of it: `tests`, the run that decided it (see tests_fact;
    the merge's, else the check's), and `files`, those it changed: how many, and the names of the first PROOF_FILES.
    """
    names = sorted(files)
    if not names:
        return {}
    info = baselines.get(workspace(), {})
    tests = info.get("merge_tests") or info.get("tests_run")
    return {**({"tests": tests} if tests else {}), "files": {"count": len(names), "paths": names[:PROOF_FILES]}}


def tell_merge(ctx, facts: dict | None) -> None:
    """Tell whoever follows the request what became of its work, as data (the chat puts it in `task_done`)."""
    emit = getattr(ctx, "emit", None)
    if facts and emit is not None:
        emit({"event": "merge", **facts})


# Heads the text of an unfinished request in the one that carries on from it (coordination/escalate.py): not the person's words now
EARLIER_REQUEST = "## The unfinished request this follows"
