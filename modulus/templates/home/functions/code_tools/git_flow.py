# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextvars
import copy
import json
import re
import shlex
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from code_tools import impact, last_change, rewind
from code_tools.change_since import (  # noqa: F401  (others import some of these from here)
    DOC_NAMES,
    DOC_SUFFIXES,
    REVIEW_DIFF_CHARS,
    _code_change_size,
    _files_tree,
    _numstat,
    _review_diff,
    _snapshot,
    _untracked,
    changed_files_since_baseline,
    changes,
    changes_since_baseline,
    code_lines_since_baseline,
    is_doc_file,
    is_test_file,
    revert,
    undo,
)
from code_tools.choosing_tests import (  # noqa: F401  (others import some of these from here)
    _changed_first,
    _files_of,
    _first_look,
    _selection,
    _tests_changed_since,
    related_tests,
)
from code_tools.commit_step import (  # noqa: F401  (others import some of these from here)
    _choose_message,
    _coauthor_trailer_args,
    _commit_rules,
    _recent_subjects,
    _unfold_leftovers,
    _usable_commit_message,
    check_message,
    prepare_commit,
)
from code_tools.held_back import (  # noqa: F401  (others import some of these from here)
    _gate_new_files,
    _secret_line,
)
from code_tools.ownership import note_outside
from code_tools.routing import (  # noqa: F401  (others import some of these from here)
    _ASK_RE,
    _QUICK_RE,
    APPROVALS,
    MIN_CONFIDENCE,
    PREFIXES,
    ROUTES,
    _findings_before,
    _route_from,
    baseline,
    route,
    route_rules,
)
from code_tools.running_tests import (  # noqa: F401  (others import some of these from here)
    OTHER_FAILED,
    PYTEST_FAILED,
    PYTEST_SUMMARY,
    PYTEST_VERBOSE,
    RELATED_TIMEOUT,
    _before,
    _cached_targeted_run,
    _failing_again,
    _full_suite,
    _known,
    _many_tests,
    _not_compared,
    _parallel,
    _processes_of,
    _run_tests_in,
    _share,
    _targeted_tests,
    _test_run,
    _tests_fact,
    _why_not_compared,
    failures,
    run_tests,
    test_command,
)
from code_tools.state import (
    _after_request,
    _baseline,
    _clip_middle,
    _is_git,
    _json,
    _passed_related,
    _results,
    _run,
    _tree_state,
    _var,
    git_names,
    run_process,
    workspace,
)
from code_tools.static_checks import (  # noqa: F401  (others import some of these from here)
    _check_tool_kind,
    _parse_check_findings,
    _run_static_checks,
    check_commands,
)
from code_tools.stopped_work import held_back, no_work_left, on_hold, says_to_merge
from code_tools.stopping import (  # noqa: F401  (others import some of these from here)
    _merge_in_time,
    _step_stopped,
    _stopping,
    _watch_step,
)
from code_tools.told import (  # noqa: F401  (others import some of these from here)
    EARLIER_REQUEST,
    NOTHING_CHANGED,
    _coding_steps,
    _current_branch,
    _keep_change,
    _not_merged,
    _proof,
    _tell_merge,
    rounds,
)
from code_tools.weakened import _test_weakening
from modulus.core.branches import already_on, git, is_ancestor, landed_by_hand, merge_trees, work_start
from modulus.core.resources.human import ask_user

# Changes of at least this many lines, tests not counted, are reviewed before the code agent reports (REVIEW_LINES
# in [vars]; 0: never), at most REVIEW_ROUNDS times per request: after that the tests decide, since each review
# costs a slow, careful model's turns and later rounds tend to find smaller things
REVIEW_LINES = 60
REVIEW_ROUNDS = 1


def _full_run_at_merge(ctx, changed: list[str]) -> bool:
    """
    Whether the merge can run the whole suite on this request's change (TEST_SCOPE "auto"), so its check needn't. Not
    when no merge follows: it works in the folder itself, it was asked not to commit (`changed`: the change's files),
    or the person decides about the merge (MERGE_APPROVAL = "ask"), who needs to know now whether the tests pass and
    may keep it on its branch.
    """
    from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE

    origin = ORIGIN_BRANCH.get()
    if (_var("TEST_SCOPE") or "auto").strip().lower() != "auto" or not origin or not ORIGIN_WORKSPACE.get():
        return False
    if (_var("MERGE_APPROVAL") or "off").lower() == "ask" or not _is_git():
        return False
    if _run(["git", "branch", "--show-current"], 10)[1].strip() == origin:
        return False
    request = str(getattr(ctx, "request", "") or "")
    return not _stays_uncommitted(request, changed)[0]


def _quick_check(changed: list[str], trusted: bool = False, at_merge: bool = False) -> dict | None:
    """
    The changed modules' own tests first, when the suite is pytest and hasn't run on these files yet: a
    change that breaks them is sent back in seconds instead of after the whole suite. Returns their
    result when they show new failures, else None (the whole suite runs as usual). With `trusted` (the
    quick route: a small, clearly specified change), passing tests settle it: a whole suite can take
    minutes for a change that took seconds. With `at_merge` the merge runs the whole suite, so what these tests
    don't settle is left to it ("due" in the result) rather than run here as well: they stop at RELATED_TIMEOUT, a run
    cut short settles nothing, and when they couldn't settle the change only the nearest run (see _first_look). Once
    such a first look has passed, the check of a revision runs only the test files changed since ("first_look" in the
    baseline: the files it was on and its result), until one of these runs or the merge's doesn't pass.
    """
    command = test_command()
    state = _tree_state()
    if not command or not state or (workspace(), state) in _results:
        return None

    def left_to_merge(summary: str, result: dict | None = None, tests: dict[str, Any] | None = None) -> dict:
        return {"ok": True, "failing": [], "output": "", **(result or {}), "command": command, "due": True,
                "tests": tests or _tests_fact("none"), "summary": f"{summary}; the whole suite is left to the merge"}

    if "pytest" not in command:
        return left_to_merge("no tests run by the check (picking a change's own needs pytest)") if at_merge else None
    paths = [line[3:].split(" -> ")[-1].strip().strip('"') for line in changed if len(line) > 3]
    # What the agent committed on the branch isn't in git's status
    paths += [name for name in changed_files_since_baseline() or [] if name not in paths]
    files, gap, recorded = _selection(paths)
    if not files:
        return left_to_merge("no tests found for the changed files") if at_merge else None
    # Passing tests settle only a change they fully cover; else they're a first look and the whole suite decides
    trusted = trusted and (gap is None or (_var("TEST_SCOPE") or "").strip().lower() == "related")
    if not trusted and not at_merge and len(files) >= impact.RELATED_MAX:
        # A module most of the suite imports: its tests take nearly as long as the whole suite, which runs anyway
        return None
    base = _baseline.setdefault(workspace(), {})
    look, tree, earlier = base.pop("first_look", None), "", ""
    if at_merge and not trusted:
        tree = _files_tree()
        revised = _tests_changed_since(look["tree"], tree) if look and tree else None
        if look and tree == look["tree"]:
            base["first_look"] = look
            return look["result"]
        if look and revised is not None:
            earlier = f"before the revision, the first look passed: {look['said']}"
            if not revised:
                base["first_look"] = look
                return left_to_merge(f"no tests run on the revised files: no test file was added or changed since the "
                                     f"first look; {earlier}")
            files = revised
    left_out, counts = "", {}
    if at_merge:
        counts = impact.test_counts(workspace())
    if at_merge and not earlier:
        picked = _changed_first(files, paths) if trusted else _first_look(files, paths, counts, recorded)
        if others := len(set(files) - set(_files_of(picked))):
            # related_selection stops at RELATED_MAX files, so there may be more than it lists
            more = "at least " if len(files) >= impact.RELATED_MAX else ""
            left_out = f"; {more}{others} more test file(s) the change can affect weren't run"
        files = picked

    def run(files: list[str]) -> dict:
        quick_cmd = f"{command} {' '.join(shlex.quote(f) for f in files)}"
        parallel = False
        if at_merge:
            # Verbose, so that a run stopped at its limit has named the tests that finished
            quick_cmd += PYTEST_VERBOSE
            parallel = _many_tests(files, counts) and bool(_parallel(command))
        # A copy: the summary is added to below
        return {**_cached_targeted_run(quick_cmd, state, drop_flaky=True, limit=RELATED_TIMEOUT if at_merge else None,
                                       parallel=parallel, settles=trusted)}
    quick = run(files)
    if (missing := quick.get("not_found")) and _files_of(files) != files:
        # The project has its own rules for what is a test, and pytest runs nothing when one of the names isn't
        whole = _files_of([name for name in files if any(path.endswith(name) for path in missing)]) or _files_of(files)
        files = list(dict.fromkeys(file if (file := name.split("::")[0]) in whole else name for name in files))
        quick = run(files)
    if part := len(set(_files_of(files)) - set(files)):
        left_out += f"; {part} test file(s) ran only in part"
    which = f"the changed modules' tests: {', '.join(files)}{left_out}"
    if earlier:
        which = f"only the test files changed since the first look: {', '.join(files)}; {earlier}"
    if quick["ok"]:
        if not trusted and at_merge:
            result = left_to_merge(f"{quick['summary']} ({which})", quick, _tests_fact("related", quick))
            if earlier or tree:
                base["first_look"] = look if earlier else {
                    "tree": tree, "result": result, "said": f"{quick['summary'].strip('= ')}, in {len(_files_of(files))} test file(s)"}
            return result
        if not trusted:
            _passed_related[(workspace(), state)] = (files, quick.get("test_count"), quick.get("counts"))
            return None
        quick["summary"] = (f"{quick['summary']} ({which}; the whole suite wasn't run by the check, going by the "
                            f"change's size or TEST_SCOPE: `{command}` runs it)")
        quick["command"] = command
        return quick
    if quick["failing"]:
        before = _before(quick["failing"], related=True)
        left = set(quick["failing"]) - set(before.get("failing", [])) - _known()
        if not left:
            # They failed before the change too: the whole suite decides
            return left_to_merge(f"{quick['summary']} ({which})", quick,
                                 _tests_fact("related", quick, passed=True)) if at_merge else None
        undecided = _not_compared(left, before)
        if at_merge and len(undecided) == len(left):
            # The merge compares them with the origin branch
            return left_to_merge(f"{quick['summary']} ({which}); {_why_not_compared(undecided)}",
                                 tests=_tests_fact("related", quick))
    elif at_merge:
        # No test failed by name: they ran out of time, or pytest couldn't start or was ended. The merge's run tells
        # whether that's the change's doing, by comparing with the origin branch
        return left_to_merge(f"{which} didn't run to the end ({quick['summary']})", {"ending": quick.get("ending", "")},
                             _tests_fact("related", quick))
    quick["summary"] = f"{quick['summary']} ({which})"
    quick["command"] = command
    return quick


# TEST_SCOPE "auto": a change of at most this many lines of code (tests and docs not counted), in at most
# SMALL_CHANGE_FILES files, is settled by its modules' own tests when they pass and reach every changed module: it lands
# without a run of the whole suite unless the origin branch moved. Any other change gets one
SMALL_CHANGE_LINES = 40
SMALL_CHANGE_FILES = 3


def _related_tests_settle(quick_route: bool) -> bool:
    """
    Whether a change's own tests, when they pass, are enough (TEST_SCOPE): "full" never, "related" always,
    "auto" (the default) for the quick route and for any small change. The whole suite runs otherwise, at the merge
    when it can (see _full_run_at_merge).
    """
    scope = (_var("TEST_SCOPE") or "auto").strip().lower()
    if scope == "full":
        return False
    if scope == "related" or quick_route:
        return True
    lines, files = _code_change_size()
    return lines <= int(_var("SMALL_CHANGE_LINES") or SMALL_CHANGE_LINES) and files <= SMALL_CHANGE_FILES


def check(text: str, ctx) -> str:
    """
    The check step (see _check); what it found is kept for the answer's evidence (see _evidence), and the change so far
    for questions about it: a request that's stopped after this never gets to the merge.
    """
    reported = _check(text, ctx)
    _record_evidence(reported)
    changed = not str(_json(reported).get("summary") or "").startswith("no files changed")
    if changed and last_change.file_of(ctx) is not None:
        _keep_change(ctx, _not_merged("the request was still being checked when this was noted", _current_branch()), reported)
    return reported


def _record_evidence(reported: str) -> None:
    """Keep a passing check's command and result for the answer, with the files it was about (checked_state)."""
    try:
        data = json.loads(reported)
    except ValueError:
        return
    if isinstance(data, dict) and data.get("passed"):
        what = data.get("summary") or ""
        base = _baseline.setdefault(workspace(), {})
        if what.startswith("no files changed"):
            base.pop("evidence", None)
            return
        base["evidence"] = f"`{data['command']}`: {what}" if data.get("command") else what
        if data.get("output"):
            base["evidence"] += f"\nThe end of its output:\n```text\n{data['output']}\n```"
        # A result from before a later change isn't shown as this change's (see _evidence)
        base["evidence_state"] = base.get("checked_state")


def _checked_lines() -> list[str]:
    """Which tests ran on the change, for the answer: the last check's command and result, and the merge's full run."""
    base = _baseline.get(workspace(), {})
    lines = []
    checked = base.get("evidence")
    if checked and base.get("evidence_state") == base.get("checked_state"):
        lines.append(f"Checked: {checked}")
    if base.get("merge_run"):
        lines.append(base["merge_run"])
    elif base.get("full_run_due"):
        lines.append("The whole suite hasn't passed on this change: it was left to the merge.")
    return lines


def _with_checks(answer: str) -> str:
    """The answer for a change that isn't merged, with which tests ran on it (nothing for documentation only)."""
    ran = [line for line in _checked_lines() if not line.startswith("Checked: only documentation changed")]
    return "\n\n".join(part for part in (answer, *ran) if part)


def _evidence(since: str) -> str:
    """
    What a change provably did, for the end of the answer, a paragraph each: which tests ran and their result, and
    each changed file with its added and removed lines, from git rather than from what the agent said it did.
    """
    lines = _checked_lines()
    files = []
    for row in _numstat(f"{since}..HEAD"):
        parts = row.split("\t")
        if len(parts) == 3:
            added, removed, name = parts
            files.append(f"{name} (+{added} -{removed})" if added != "-" else f"{name} (binary)")
    if files:
        more = f" and {len(files) - 12} more" if len(files) > 12 else ""
        lines.append(f"Changed: {', '.join(files[:12])}{more}")
    return "\n\n".join(lines)


def _new_failures(result: dict, related: bool = False) -> tuple[bool, list[str], dict[str, str]]:
    """
    Whether a test run is a pass for the change, the tests failing in it that didn't before (see _before), and those that
    couldn't be compared, with the reason: they don't let the change pass either.
    """
    if result["ok"]:
        return True, [], {}
    if result.get("unfinished"):
        return False, [], {}
    if (_var("TEST_BASELINE") or "true").lower() == "false":
        # Nothing to compare with: every failure counts
        new = sorted(set(result["failing"]) - _known())
        return not new and bool(result["failing"]), new, {}
    before = _before(result["failing"], related)
    left = set(result["failing"]) - set(before.get("failing", [])) - _known()
    undecided = _not_compared(left if result["failing"] else [""], before)
    new = sorted(left - set(undecided))
    # Without names for what failed (not pytest), only a run that failed before too is a pass
    return not left and (bool(result["failing"]) or before.get("ok") is False), new, undecided


def _cut_short(ctx, step: str) -> str:
    """Why a step's agent had to stop before it was finished, in words; "" when it ended by itself."""
    from modulus.core.resources.agent import CUT_SHORT

    last = next((entry for entry in reversed(getattr(ctx, "trace", None) or []) if entry.get("step") == step), {})
    return CUT_SHORT.get(last.get("cut_short") or "", "")


def _check(text: str, ctx) -> str:
    """
    After a change: run the tests if any file changed, and compare with the baseline. JSON with "passed": true
    when nothing fails that didn't fail before (or nothing changed), and what failed otherwise.
    """
    root = workspace()
    if ctx is not None and ctx.step == "check_quick" and (cut := _cut_short(ctx, "quick")):
        # Not finished, so there's nothing to test yet
        ctx.notice(f"The lead agent takes over, because the quick agent was cut short: {cut}")
        return json.dumps({"passed": False, "command": None, "summary": f"the quick agent was cut short: {cut}",
                           "new_failures": [], "verdict": "fix", "cut_short": True, "note": (
                               "The quick agent had to stop before it was finished; its change so far is in the working tree, "
                               "and no tests ran on it. Take over: check it with git diff, and do what's left of the "
                               "request. What it said: " + (ctx.outputs.get("quick") or "")[:3000])})
    _watch_step(ctx)
    # A resumed run's leftover work, committed when its worktree closed, is part of the change: back in the working
    # tree it is checked as changed (a clean tree would look like nothing changed) and committed with a real message
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH
    origin = ORIGIN_BRANCH.get()
    if origin:
        _unfold_leftovers(ORIGIN_BASE.get() or origin)
        from code_tools.update import unfinished
        waiting = unfinished()
        if waiting:
            return json.dumps({"passed": False, "command": "update_branch", "summary": waiting, "new_failures": [],
                               "verdict": "fix"})
    before = _baseline.setdefault(root, {})
    # What an earlier round's check left to the merge, or ran in full, was about other files
    before.pop("full_run_due", None)
    before.pop("full_tree", None)
    before.pop("tests_run", None)
    if before.pop("merge_tests", {}).get("status", "passed") != "passed":
        # The whole suite found what the first look hadn't: the next check looks at all of it again
        before.pop("first_look", None)
    state = _tree_state()
    changed = _run(["git", "-c", "core.quotePath=false", "status", "--porcelain"], 30)[1].splitlines() if state else []
    if state and before.get("state") == state:
        _baseline.setdefault(root, {})["checked_state"] = state
        return json.dumps({"passed": True, "summary": "no files changed", "changed": [], "verdict": "done"})
    files = changed_files_since_baseline()
    # Git couldn't say: then the whole suite tells, rather than the tests of the files it did name
    unknown = files is None and bool(before.get("snapshot"))
    if state and before.get("state") and not files and not unknown:
        # HEAD or index changed (e.g. a git commit) without changing any working-tree file contents
        _baseline.setdefault(root, {})["checked_state"] = state
        return json.dumps({"passed": True, "summary": "no files changed since baseline", "changed": changed[:50], "verdict": "done"})
    # Until some run
    before["tests_run"] = _tests_fact("none")
    if files and all(is_doc_file(f) for f in files):
        # Documentation only: no test can fail because of it, and a reviewer on the strong tier would cost
        # more than the change did
        if state:
            _baseline.setdefault(root, {})["checked_state"] = state
        return json.dumps({"passed": True, "summary": f"only documentation changed ({', '.join(files[:10])}): tests "
                                                      f"and review skipped", "changed": changed[:50], "verdict": "done"})
    branch = _run(["git", "branch", "--show-current"], 10)[1].strip() if _is_git() else ""
    static = _run_static_checks(changed_files=files)
    check_notes = static["notes"]
    found = set(static["findings"]) - _known()
    old = _findings_before(before) if found else []
    new_check = sorted(found - set(old or []))
    if new_check:
        _baseline.setdefault(root, {}).pop("checked_state", None)
        summary = f"{len(new_check)} new static check finding(s)"
        if old is None:
            summary = (f"{len(new_check)} static check finding(s); it can't be told which were there before the change "
                       f"(git couldn't check out the files from before it)")
        if check_notes:
            summary += f" ({'; '.join(check_notes)})"
        report = {
            "passed": False,
            "command": "; ".join(static["commands"]),
            "summary": summary,
            "new_failures": new_check,
            "changed": changed[:50],
            "output": static["output"],
            "branch": branch,
            "verdict": "fix",
        }
        if ctx is not None and ctx.step == "check_quick":
            report["note"] = ("The quick agent's change (still in the working tree) introduced static check findings. "
                              "Take over: check its change with git diff, then fix or redo it. What it said: "
                              + (ctx.outputs.get("quick") or "")[:1500])
        return json.dumps(report)
    quick_route = ctx is not None and getattr(ctx, "step", "") == "check_quick"
    scope = (_var("TEST_SCOPE") or "auto").strip().lower()
    # Only a flow with a merge step can leave the whole suite to it
    at_merge = getattr(ctx, "step", "") in ("check", "check_quick") and _full_run_at_merge(ctx, files or [])
    result = None if scope == "full" or unknown else _quick_check(changed, trusted=_related_tests_settle(quick_route),
                                                                  at_merge=at_merge)
    full = result is None
    if result is None:
        tree = _files_tree() if origin and state else ""
        passed_entry = _passed_related.get((root, state)) if state else None
        passed_files, passed_count, passed_counts = passed_entry if passed_entry else (None, None, None)
        result = _test_run(skip_files=passed_files, skipped_count=passed_count, skipped_counts=passed_counts)
        if result["command"] is not None:
            # The merge relies on this run only for exactly these files: not if they changed while it waited its turn
            before["full_tree"] = tree if _results.get((root, state)) is result else ""
    before["full_run_due"] = bool(result.get("due"))
    if result["command"] is None:
        if state:
            _baseline.setdefault(root, {})["checked_state"] = state
        summary = result["summary"]
        if check_notes:
            summary += f"; {'; '.join(check_notes)}"
        return json.dumps({"passed": True, "summary": summary, "changed": changed[:50], "verdict": "done"})
    passed, new, undecided = _new_failures(result, related=not full)
    before["tests_run"] = result.get("tests") or _tests_fact("full" if full else "related", result, passed)
    # Fewer tests than at the baseline means something only when all of them ran
    test_count = result.get("test_count") if full else None
    summary = result["summary"]
    if passed and result["failing"]:
        summary += "; nothing that fails is new"
    if undecided:
        summary += f"; {_why_not_compared(undecided)}"
    if check_notes:
        summary += f"; {'; '.join(check_notes)}"
    # A pass has output only when it was left to the merge because the tests ended without saying what failed
    output = (result.get("ending", "") if result.get("due") else "") if passed else result["output"]
    report = {"passed": passed, "command": result["command"], "summary": summary, "new_failures": new,
              "changed": changed[:50], "branch": branch, "output": output}
    if any(undecided):
        report["not_compared"] = sorted(undecided)
    if passed and state:
        # Re-read after tests run so test-generated artifacts (e.g. __pycache__) don't trigger a spurious recheck
        _baseline.setdefault(root, {})["checked_state"] = _tree_state() or state
    elif not passed:
        _baseline.setdefault(root, {}).pop("checked_state", None)
        before.pop("first_look", None)
    report["verdict"] = "done" if passed else "fix"
    if passed and ctx is not None and ctx.step == "check":
        diff, new_files, lines = changes_since_baseline()
        threshold = int(_var("REVIEW_LINES") or REVIEW_LINES)
        reviews = _baseline.get(root, {}).get("reviews", 0)
        if diff:
            report.update(changed_lines=lines, diff_command=diff, new_files=new_files)
        test_changes = _test_weakening(
            diff,
            _baseline.get(root, {}).get("test_count"),
            test_count,
        )
        if test_changes:
            report["test_changes"] = test_changes
        needs_review = bool(test_changes) or (
            bool(threshold) and bool(diff) and code_lines_since_baseline() >= threshold
        )
        if needs_review and diff and reviews < int(_var("REVIEW_ROUNDS") or REVIEW_ROUNDS):
            _baseline.setdefault(root, {})["reviews"] = reviews + 1
            # A change this size (or one that weakens tests) is read by the reviewer before the code agent reports
            # it, with the diff in hand: reading it with tools would cost turns, each resending everything
            report["verdict"] = "review"
            report["what_the_code_said"] = (ctx.outputs.get("lead") or "")[:3000]
            report["diff"] = _review_diff(diff, new_files)
    elif passed and ctx is not None and ctx.step == "check_quick":
        diff, new_files, lines = changes_since_baseline()
        test_changes = _test_weakening(
            diff,
            _baseline.get(root, {}).get("test_count"),
            test_count,
        )
        if test_changes:
            report["test_changes"] = test_changes
            report["verdict"] = "review"
            report["note"] = (
                "The quick agent's change (still in the working tree) weakened tests: "
                + "; ".join(test_changes[:10])
                + ". Take over: check its change with git diff, restore weakened tests unless the request "
                "asks for it, and fix or redo the change. What it said: "
                + (ctx.outputs.get("quick") or "")[:1500]
            )
    if not passed and ctx is not None and ctx.step == "check_quick":
        report["note"] = ("The quick agent's change (still in the working tree) makes these tests fail. Take over: "
                          "check its change with git diff, then fix or redo it. What it said: "
                          + (ctx.outputs.get("quick") or "")[:1500])
    return json.dumps(report)


@contextmanager
def _origin_copy(root: Path) -> Iterator[Callable[[], Path | None]]:
    """Gives a function that returns a worktree of the origin branch's tip (HEAD^1 in `root`), made on first use."""
    import subprocess
    import tempfile

    origin_scratch: list[Path] = []

    def _origin_tree() -> Path | None:
        if origin_scratch:
            return origin_scratch[0]
        head1 = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD^1"],
            capture_output=True, text=True,
        )
        if head1.returncode != 0 or not head1.stdout.strip():
            return None
        tmp = Path(tempfile.mkdtemp(prefix="modulus-origin-base-"))
        add = subprocess.run(
            ["git", "-C", str(root), "worktree", "add", "--detach", "--quiet", str(tmp), head1.stdout.strip()],
            capture_output=True, text=True,
        )
        if add.returncode != 0:
            shutil.rmtree(tmp, ignore_errors=True)
            return None
        origin_scratch.append(tmp)
        return tmp

    try:
        yield _origin_tree
    finally:
        for tmp in origin_scratch:
            subprocess.run(["git", "-C", str(root), "worktree", "remove", "--force", str(tmp)],
                           capture_output=True, text=True)
            shutil.rmtree(tmp, ignore_errors=True)


def _verify_merged(folder: str, changed: list[str]) -> str | None:
    """
    Why the merged tree in `folder` is broken, or None. Parses the changed TOML and JSON files first (a
    duplicate key is a parse error), then runs the static checks and the tests (see _test_merged), counting only
    failures that the origin branch's tip (HEAD^1 in `folder`) doesn't already have.
    """
    import tomllib

    root = Path(folder)
    for name in changed:
        path = root / name
        if not path.is_file() or path.suffix not in (".toml", ".json"):
            continue
        try:
            if path.suffix == ".toml":
                tomllib.loads(path.read_text(encoding="utf-8"))
            else:
                json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            return f"{name} doesn't parse after the merge: {exc}"

    with _origin_copy(root) as _origin_tree:
        commands, _ = check_commands()
        for command in commands:
            try:
                code, out = run_process(command, root, 120, _stopping())
            except TimeoutError:
                return f"{command} didn't finish in 120s on the merged tree"
            if code != 0:
                findings = _parse_check_findings(out)
                if findings:
                    if not set(findings) - _known():
                        continue
                    origin_dir = _origin_tree()
                    if origin_dir is not None:
                        try:
                            _, orig_out = run_process(command, origin_dir, 120, _stopping())
                        except TimeoutError:
                            orig_out = ""
                        new_findings = sorted(set(findings) - set(_parse_check_findings(orig_out)) - _known())
                        if not new_findings:
                            continue
                return f"{command} fails on the merged tree:\n{_clip_middle(out.strip(), 3000)}"
        return _test_merged(root, _origin_tree)


def _verify_rest(folder: str, changed: list[str]) -> str | None:
    """
    What the check left to the merge, for a change that lands as it was checked (the origin branch hasn't moved, or it's
    applied with the person's uncommitted files): only the tests, since the static checks ran on these files.
    """
    with _origin_copy(Path(folder)) as origin_tree:
        return _test_merged(Path(folder), origin_tree)


def _test_merged(root: Path, origin_tree: Callable[[], Path | None]) -> str | None:
    """
    Why the tests fail on the merged tree in `root` and not on the origin branch, or None: one run of the whole suite.
    Tests that fail run again by name, there and on the merged tree: one that passes the second time is flaky, and is
    kept for the answer (see _flaky_note).
    """
    tests = test_command()
    if not tests:
        return None
    whole = tests + _parallel(tests)
    info = _baseline.setdefault(workspace(), {})
    with _full_suite():
        # What it is until it has ended: a merge out of time leaves here
        info["merge_tests"] = {"scope": "full", "status": "stopped"}
        result = _run_tests_in(root, whole, " (on the merged result)")
    problem = None if result["ok"] else _merge_failures(root, tests, whole, result, origin_tree)
    info["merge_tests"] = _tests_fact("full", result, passed=problem is None)
    info.pop("merge_run", None)
    if problem is None:
        old = "" if result["ok"] else " (nothing that fails is new, or it passed when run again)"
        info["merge_run"] = f"Checked at the merge, the whole suite on the result: `{tests}`: {result['summary']}{old}"
    return problem


def _merge_failures(root: Path, tests: str, whole: str, result: dict,
                    origin_tree: Callable[[], Path | None]) -> str | None:
    """What a failed full run on the merged tree says against the change, or None (see _test_merged)."""
    if result.get("unfinished"):
        # Nothing to compare: not even that the origin branch's tests can't finish either makes this a pass
        return f"it can't be told whether the tests pass on the merged tree. {result['output'][-2000:]}"
    new_failing = sorted(set(result["failing"]) - _known())
    if result["failing"] and not new_failing:
        return None
    # The check compared nothing when it left the whole suite to this run: what it lets through, this does too
    due = bool(_baseline.get(workspace(), {}).get("full_run_due"))
    every_failure_counts = due and (_var("TEST_BASELINE") or "true").lower() == "false"
    not_told = ""
    if result["failing"] and not every_failure_counts:
        origin_dir = origin_tree()
        # Only when every test ran, and these failed: after a run that ended early (-x, a file that
        # doesn't import), a rerun that passes says nothing about the tests that never ran
        if "pytest" in tests and result["code"] == 1 and not result.get("stopped_early") and all(
                (root / name.split("::")[0]).is_file() for name in new_failing):
            there = [name for name in new_failing
                     if origin_dir is not None and (origin_dir / name.split("::")[0]).is_file()]
            no_word_there: dict[str, str] = {}
            old = _failing_again(origin_dir, tests, there, " (the failing tests, on the origin branch)",
                                 no_word_there)[0] if origin_dir is not None and there else set()
            left = [name for name in new_failing if name not in old]
            if not left:
                return None
            no_word: dict[str, str] = {}
            again, unknown, output = _failing_again(root, tests, left, " (once more on the merged result)", no_word)
            broken = [name for name in left if name in again | unknown]
            flaky = [name for name in left if name not in broken]
            if flaky:
                _baseline.setdefault(workspace(), {})["merge_flaky"] = flaky
            if not broken:
                return None
            # Only what was seen is said to fail, or not to: a rerun that couldn't finish shows neither
            undecided = {name: no_word_there[name] for name in broken if name in no_word_there and name not in no_word}
            seen = [name for name in broken if name not in no_word and name not in undecided]
            more = f" and {len(seen) - 20} more" if len(seen) > 20 else ""
            said = [f"these tests fail on the merged tree and not on the origin branch: {', '.join(seen[:20])}{more}"
                    ] if seen else []
            if undecided:
                said.append(f"tests fail on the merged tree, and {_why_not_compared(undecided, 'on the origin branch')}")
            if no_word:
                said.append(f"it can't be told whether these tests, which failed on the merged tree, pass there when run "
                            f"again: {', '.join(sorted(no_word)[:20])} ({'; '.join(dict.fromkeys(no_word.values()))})")
            return "; ".join(said) + f"\n{output[-2000:]}"
        if origin_dir is not None:
            with _full_suite():
                origin_result = _run_tests_in(origin_dir, whole, " (on the origin branch)")
            new_failing = sorted(set(result["failing"]) - set(origin_result["failing"]) - _known())
            if not new_failing:
                return None
            if origin_result.get("unfinished"):
                not_told = _why_not_compared({"": origin_result["summary"]}, "on the origin branch")
    elif due and not every_failure_counts:
        # No names for what failed (not pytest): a suite that fails on the origin branch too isn't the change's doing
        origin_dir = origin_tree()
        if origin_dir is not None:
            with _full_suite():
                there_too = _run_tests_in(origin_dir, whole, " (on the origin branch)")
            if there_too.get("unfinished"):
                not_told = _why_not_compared({"": there_too["summary"]}, "on the origin branch")
            elif not there_too["ok"]:
                return None
    return (f"the tests fail on the merged tree ({result['summary']}{'; ' + not_told if not_told else ''}): "
            + ", ".join(new_failing[:20]) + "\n" + result["output"][-2000:])


def _flaky_note() -> str:
    """The tests the merge's re-check found flaky, said once for the answer ("" when there are none)."""
    flaky = _baseline.get(workspace(), {}).pop("merge_flaky", [])
    if not flaky:
        return ""
    more = f" and {len(flaky) - 20} more" if len(flaky) > 20 else ""
    return (f"Flaky tests, which failed in the full run on the merged result and passed when run again: "
            f"{', '.join(flaky[:20])}{more}")


def merge(text: str, ctx) -> str:
    """
    Flow step: merge the request's change (see _merge), and name in the answer the files it changed outside the
    workspace, with their backups: no branch, diff or merge has those. When the commit agent's message was rejected,
    "commit_message" in the JSON says why, so the run's history has it.
    """
    rejected: dict = {}
    files: list[str] = []
    with _merge_in_time(ctx):
        result = _merge(text, ctx, rejected, files)
    data = json.loads(result)
    if data.get("merge"):
        if data["verdict"] != "queued":      # that one is kept before its merge can end
            _keep_change(ctx, data["merge"])
        data["merge"].update(_proof(files))
        note_outside(files)
        result = json.dumps(data)
    _tell_merge(ctx, data.get("merge"))
    if rejected:
        data["commit_message"] = rejected
        result = json.dumps(data)
    note = rewind.outside_note()
    if not note:
        return result
    if data["verdict"] not in ("fix", "recheck"):    # those come back here
        data["answer"] = "\n\n".join(part for part in (data["answer"], note) if part)
    return json.dumps(data)


def _merge(text: str, ctx, rejected: dict | None = None, files: list[str] | None = None) -> str:
    """
    Flow step: commit uncommitted work in the isolated worktree and merge the flow branch into the
    origin branch. Returns JSON with "verdict" ("merged", "nothing", "recheck", or "fix") and "answer".
    A merge that runs out of time (see _merge_in_time) is "nothing", with where the work is in the answer. For a session
    that reports to a coordinator it's "queued": the merge goes on after the request (see _queue_merge).
    When the request ends here, "merge" holds what became of its work: `merged`, and the `commit` and `branch` it's on,
    or `why_not_merged` and the `branch` or folder (`worktree`) that has it, if any.
    `rejected` is filled in when a message of the commit agent's was: each one with why, and the subject used instead.
    `files` gets the files of the change, once it's known that there is one (for _proof).
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    files = files if files is not None else []

    _watch_step(ctx)
    quick = getattr(ctx, "step", "") == "merge_quick"
    if ctx is not None and quick:
        answer = ctx.outputs.get("quick") or ""
    elif ctx is not None:
        answer = ctx.outputs.get("lead") or ctx.outputs.get("quick") or ""
    else:
        answer = text or ""
    if _known():
        answer += "\n\nLeft failing as known issues, as you chose:\n" + "\n".join(f"- {name}" for name in sorted(_known()))

    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    _baseline.get(workspace(), {}).pop("merge_run", None)
    if not orig_ws or not orig_br or not _is_git():
        files += changed_files_since_baseline() or []
        return json.dumps({"verdict": "nothing", "answer": _with_checks(answer), "merge": _not_merged(
            "it worked in the folder itself, with no branch to merge", worktree=str(workspace()))})

    root = workspace()
    # Started from a snapshot of the person's uncommitted files: the snapshot isn't the change
    base = ORIGIN_BASE.get()
    start = _baseline.get(root, {}).get("start")
    # Before the leftovers are taken apart: that's no change of this request
    untouched = bool(start and on_hold() and _tree_state() == start)
    _unfold_leftovers(base or orig_br)
    status = _run(["git", "status", "--porcelain"], 30)[1].strip()
    ahead_out = _run(["git", "rev-list", "--count", f"{base or orig_br}..HEAD"], 10)[1].strip()
    has_commits = ahead_out.isdigit() and int(ahead_out) > 0
    began = _baseline.get(root, {}).get("began") or _baseline.get(root, {}).get("snapshot")
    if not status and not has_commits and began and landed_by_hand(root, orig_br, began):
        note = f"This work is already on {orig_br}: there was nothing left to merge."
        answer = _with_checks(answer)
        return json.dumps({"verdict": "merged", "answer": f"{answer}\n\n{note}" if answer else note, "merge": {
            "merged": True, "branch": orig_br, "commit": _run(["git", "rev-parse", orig_br], 10)[1].strip()}})
    if not status and not has_commits:
        return json.dumps({"verdict": "nothing", "answer": answer, "merge": _not_merged(NOTHING_CHANGED)})
    request = str(getattr(ctx, "request", "") or "") if ctx is not None else ""
    asked = request.partition(EARLIER_REQUEST)[0]
    on_branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    stays = held_back(asked, on_branch, orig_br, untouched)
    if has_commits and not status and start and _tree_state() == start and (stays or not ASKS_TO_MERGE.search(asked)):
        # This request changed nothing: what's on the branch is an earlier request's unmerged work, which waits to
        # be asked for rather than going in with an answer to something else
        note = f"Earlier unmerged work is still on {on_branch} (`git diff {orig_br}...{on_branch}` shows it): " + (
            f"{stays}." if stays else f"say \"merge it\" to merge it into {orig_br}.")
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{note}" if answer else note,
                           "merge": _not_merged(stays or f"{NOTHING_CHANGED}, and an earlier request's work still isn't "
                                                "merged", on_branch)})

    state = _tree_state()
    checked_state = _baseline.get(root, {}).get("checked_state")
    due = bool(_baseline.get(root, {}).get("full_run_due"))
    if state and checked_state != state or due and not _full_run_at_merge(ctx, changed_files_since_baseline() or []):
        # The files changed since the check, or a setting did and the merge won't run what the check left to it
        return json.dumps({"verdict": "recheck", "answer": answer})

    branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    held: dict[str, str] = {}
    caches: list[str] = []
    staged = False
    if status:
        caches, held = _gate_new_files()
        _run(["git", "add", "-A"], 60)
        if caches or held:
            _run(["git", "reset", "-q", "--", *caches, *held], 60)
        staged = _run(["git", "diff", "--cached", "--quiet"], 30)[0] != 0
    left_out = ""
    if held:
        note = ", ".join(f"{f} ({why})" for f, why in held.items())
        left_out = (f"\n\nNew files left out of the commit, copied to your working tree uncommitted for you to "
                    f"decide: {note}")
        answer += left_out
    if status and not staged and not has_commits:
        _hand_over(held, caches, orig_ws)
        files += held
        return json.dumps({"verdict": "nothing", "answer": answer, "merge": _not_merged(
            "it only made new files that were left out of the commit, uncommitted in the checkout",
            worktree=orig_ws) if held else _not_merged(NOTHING_CHANGED)})
    if status and staged:
        identity: list[str] = []
        if _run(["git", "config", "user.name"], 10)[0] != 0:
            identity += ["-c", "user.name=modulus"]
        if _run(["git", "config", "user.email"], 10)[0] != 0:
            identity += ["-c", "user.email=modulus@localhost"]
        message, wrong = _choose_message(text, ctx, quick, request, rejected if rejected is not None else {})
        trailer_args = _coauthor_trailer_args(message)
        code, out = _run(["git", *identity, "commit", *trailer_args, "-m", message], 60)
        if code != 0:
            return json.dumps({
                "verdict": "fix",
                "answer": answer,
                "command": "git commit",
                "summary": f"Could not commit changes: {out.strip()}",
                "new_failures": [],
                "branch": branch,
                "reason": out.strip(),
            })
        if wrong:
            answer = f"{answer}\n\n{wrong}" if answer else wrong

    if not branch:
        sha = _run(["git", "rev-parse", "--short", "HEAD"], 10)[1].strip()
        branch = f"modulus/detached-{sha}"
        code, out = _run(["git", "checkout", "-b", branch], 30)
        if code != 0:
            return json.dumps({
                "verdict": "fix",
                "answer": answer,
                "command": "git checkout",
                "summary": f"Could not put detached HEAD on a branch: {out.strip()}",
                "new_failures": [],
                "branch": branch,
                "reason": out.strip(),
            })
    if branch == orig_br:
        files += changed_files_since_baseline() or []
        tip = _run(["git", "rev-parse", "HEAD"], 10)[1].strip()
        return json.dumps({"verdict": "nothing", "answer": _with_checks(answer),
                           "merge": {"merged": True, "commit": tip, "branch": branch}})

    since = work_start(root, orig_br, base)
    files += _own_files(orig_br, since if base else None)
    where, why = ("", "") if stays else _stays_uncommitted(request, files)
    if not stays:
        _hold_branch(branch, (why or "the request asked not to commit it") if where else "")
    if where == "branch":
        stays = f"{why}. To have it merged, send \"merge it\""
    if stays:
        _hand_over(held, caches, orig_ws)
        said = f"Left on branch {branch}, not merged into {orig_br}: {stays}."
        return json.dumps({"verdict": "nothing", "answer": "\n\n".join(part for part in (_with_checks(answer), said) if part),
                           "merge": _not_merged(stays, branch)})
    if where:
        said, facts = _leave_uncommitted(_with_checks(answer), branch, orig_ws, orig_br, base, why, held, caches)
        return json.dumps({"verdict": "nothing", "answer": said, "merge": facts})
    decided = _merge_decision(branch, orig_br, since)
    if decided is not None:
        verdict, said = decided
        if verdict == "fix":
            return json.dumps({"verdict": "fix", "answer": answer, "command": "merge approval",
                               "summary": f"The person didn't merge it yet, and said: {said}", "new_failures": [],
                               "branch": branch, "reason": said})
        _hand_over(held, caches, orig_ws)
        answer = _with_checks(answer)
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{said}" if answer else said,
                           "merge": _not_merged('left on its branch for the person to merge (MERGE_APPROVAL = "ask")',
                                                branch)})
    since, tree = _run(["git", "rev-parse", f"{since}^{{commit}}", "HEAD^{tree}"], 10)[1].split()[-2:]
    # A full run at the check counts only for exactly the files being merged: not when some were left out of the commit,
    # or a commit hook changed them
    due = due or _baseline.get(root, {}).get("full_tree", tree) != tree
    change = _Change(answer, branch, orig_ws, orig_br, base, root, held, caches, left_out, since, due, tuple(files))
    return _queue_merge(change, ctx) or _land(change, ctx)


@dataclass(frozen=True)
class _Change:
    """A change committed on its branch, with all its merge needs to know."""

    # What the lead said, which the merge's own words are added to
    answer: str
    branch: str
    orig_ws: str
    orig_br: str
    # The snapshot of the person's uncommitted files the branch started from, if any
    base: str | None
    root: Path
    # New files left out of the commit, with why, and the caches among them; and what the answer says of the first
    held: dict[str, str]
    caches: list[str]
    left_out: str
    # The commit the change is compared with, for the evidence
    since: str
    # The whole suite hasn't passed on exactly these files
    due: bool
    # The files it changed
    files: tuple[str, ...] = ()


def _land(change: _Change, ctx, on_landed: Callable[[str], None] | None = None) -> str:
    """Merge a committed change into the origin branch: the merge step's JSON (see _merge)."""
    from modulus.core.resources.agent import Stopped
    from modulus.core.resources.flow import merge_flow_branch

    answer, branch, orig_ws, orig_br, base = change.answer, change.branch, change.orig_ws, change.orig_br, change.base
    root, held, caches, left_out, since = change.root, change.held, change.caches, change.left_out, change.since
    landed: list[str] = []

    def note_landed(commit: str) -> None:
        landed.append(commit)
        if on_landed is not None:
            on_landed(commit)
    try:
        ok, msg = merge_flow_branch(orig_ws, orig_br, branch, worktree=str(root), verify=_verify_merged, base=base,
                                    stopped=_stopping(), on_landed=note_landed,
                                    verify_rest=_verify_rest if change.due else None)
    except Stopped as exc:
        if ctx is None or not getattr(ctx, "timeout", None) or ctx.stopped():
            raise       # the person stopped the request
        # Nothing is handed over to the person's checkout: what was left out of the commit stays with the work (the
        # worktree commits it to the branch when it closes), except the caches
        _hand_over({}, caches, orig_ws)
        if left_out:
            answer = answer.replace(left_out, left_out.replace("copied to your working tree uncommitted",
                                                               "kept on the branch in a commit of their own"))
        notes = [_with_checks(answer), f"not merged: the check timed out; the work is on branch {branch}"]
        if str(exc) != str(Stopped()):
            notes.append(str(exc))
        return json.dumps({"verdict": "nothing", "answer": "\n\n".join(note for note in notes if note),
                           "merge": _not_merged("the check timed out", branch)})
    flaky = _flaky_note()
    if flaky:
        answer = f"{answer}\n\n{flaky}" if answer else flaky
    if not ok and msg.startswith(PERSON_SIDE):
        # Refused by the state of the person's checkout (another branch, their own uncommitted files in the way):
        # nothing the lead can change fixes that, so the answer goes out now and says where the work is
        note = f"Not merged yet: {msg}"
        answer = _with_checks(answer)
        return json.dumps({"verdict": "nothing", "answer": f"{answer}\n\n{note}" if answer else note,
                           "merge": _not_merged(msg, branch)})
    if not ok:
        return json.dumps({
            "verdict": "fix",
            "answer": answer,
            "command": "merge",
            "summary": msg,
            "new_failures": [],
            "branch": branch,
            "reason": msg,
        })
    # A queued merge has no brief here: the next request finds the branch without work (baseline)
    no_work_left()
    _hand_over(held, caches, orig_ws)
    merged_line = msg if msg.startswith(("Applied", "Everything on")) else f"Merged {branch} into {orig_br}."
    evidence = _evidence(since)
    if evidence:
        # Paragraphs of their own: the answer is shown as Markdown, which would run single lines together
        merged_line += "\n\n" + evidence
    merged_answer = f"{answer}\n\n{merged_line}" if answer else merged_line
    if msg.startswith("Applied"):
        facts = _not_merged("applied uncommitted to the checkout, because it needs the uncommitted files there",
                            worktree=orig_ws)
    else:
        facts = {"merged": True, "branch": orig_br, **({"commit": landed[0]} if landed else {})}
    return json.dumps({"verdict": "merged", "answer": merged_answer, "merge": facts})


# How long a queued merge may work (seconds), its waits for its turn, the locks and the test slot not counted, nor its
# pytest runs, which have limits of their own (suite_watch): with another test command, two runs of the whole suite of up
# to TEST_TIMEOUT each, as the merge step's own limit in flows/coding.toml
QUEUED_MERGE_SECONDS = 2100


def _conflicting_files(change: _Change) -> list[str]:
    """
    The files in which a committed change conflicts with the origin branch as it is now, for the lead to settle. None
    when that can't be told, or when it isn't the lead's to settle: then the merge finds out, and says so.
    """
    from modulus.core.worktree import _flatten_merges, _replay_after

    folder, branch, base = change.orig_ws, change.branch, change.base
    try:
        found = git(folder, "rev-parse", "--verify", "-q", f"refs/heads/{change.orig_br}^{{commit}}")
        head = found.stdout.strip()
        if found.returncode != 0 or is_ancestor(folder, head, branch):
            return []
        merged = merge_trees(folder, head, branch)
        files = merged.conflicts if merged is not None else []
        if base:
            persons = merge_trees(folder, head, base)
            if persons is None or persons.conflicts:
                return []       # update_branch refuses: only the person can settle their own uncommitted files
            # What lands is the work without those files, so it's replayed as the merge does it
            start, target, problem = _flatten_merges(folder, change.orig_br, head, branch, base)
            if not problem:
                files = _replay_after(folder, head, target, start or base, None)[2]
        return [] if not files or already_on(folder, head, branch, base) else files
    except Exception as exc:
        print(f"[modulus] warning: couldn't tell whether {branch} conflicts with {change.orig_br}, so its merge will: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def _queue_merge(change: _Change, ctx) -> str | None:
    """
    For a session that reports to a coordinator: queue the merge of a committed change (modulus/core/merge_queue.py),
    which goes on after the request and takes over its worktree. How it ends is told to the coordinator, not to the
    lead: a failure's fix is a request of its own. A change that conflicts with the origin branch already isn't queued:
    it goes back to the lead. The merge step's JSON, or None when the merge belongs in the request: no coordinator, no
    worktree of its own to leave it, MERGE_APPROVAL = "ask", or a queue that can't be written.
    """
    from modulus.core import merge_queue
    from modulus.core.session_bus import coordinator_of, current_session_context, with_session_context
    from modulus.core.worktree import current_flow_worktree

    session, tree = current_session_context(), current_flow_worktree()
    coordinator = coordinator_of() if ctx is not None and session and tree is not None else None
    if coordinator is None or session is None or tree is None or _asks_before_merging():
        return None
    conflicts = _conflicting_files(change)
    if conflicts:
        why = (f"Merge conflict merging {change.branch} into {change.orig_br}: commits made to {change.orig_br} since "
               f"conflict with the change in {', '.join(conflicts)}. It wasn't queued to merge: bring {change.orig_br} "
               f"into the branch with update_branch, settle the conflict, and report again.")
        return json.dumps({"verdict": "fix", "answer": change.answer, "command": "merge", "summary": why,
                           "new_failures": [], "branch": change.branch, "reason": why})
    # The merge's own copy: it reads whether the full run is due, and notes that run and its flaky tests
    info = copy.deepcopy(_baseline.get(change.root, {}))
    teller = _Teller(change, coordinator.session_id, session, last_change.file_of(ctx))

    def work(stopped: Callable[[], bool]) -> tuple[dict, str]:
        _after_request.set(True)
        with tree.entered(), with_session_context(**session):
            _baseline[change.root] = info
            try:
                facts, said = _land_queued(change, stopped, teller.landed)
                return {**facts, **_proof(change.files)}, said
            finally:
                _baseline.pop(change.root, None)

    try:
        # On a context of its own, with nothing of the request's: its stop flag, its clocks, its agent
        queued = merge_queue.QueuedMerge(change.orig_ws, change.branch, str(change.root),
                                         lambda stopped: contextvars.Context().run(work, stopped), teller.ended)
    except OSError:
        return None
    try:
        teller.queued(queued.lock)
    except OSError:
        queued.withdraw()
        return None
    facts = {**_not_merged("it's queued to merge", change.branch, str(change.root)), "queued": True}
    _keep_change(ctx, facts)
    tree.hand_over()
    queued.start(tree.released)
    after = f", after {queued.ahead} other merge{'' if queued.ahead == 1 else 's'}" if queued.ahead else ""
    note = (f"Queued to merge: branch {change.branch} merges into {change.orig_br}{after}. How it went comes in a "
            f"report of its own.")
    answer = change.answer
    if change.left_out:
        copied = "copied to your working tree uncommitted"
        answer = answer.replace(change.left_out, change.left_out.replace(copied, f"{copied} once it merges"))
    return json.dumps({"verdict": "queued", "answer": "\n\n".join(p for p in (_with_checks(answer), note) if p),
                       "merge": facts})


def _land_queued(change: _Change, stopped: Callable[[], bool], on_landed: Callable[[str], None]) -> tuple[dict, str]:
    """Land a queued change when its turn comes: what became of it (see _not_merged), and the rest of what to say."""
    from modulus.core.worktree import remove_worktree, uncommitted_files

    where = (change.branch, str(change.root))
    if _asks_before_merging():
        return _not_merged('MERGE_APPROVAL was set to "ask" while it was queued, so the person decides', *where), ""
    ctx = SimpleNamespace(timeout=QUEUED_MERGE_SECONDS, stopped=stopped)
    with _merge_in_time(ctx):
        # The request's answer has the lead's words already
        done = json.loads(_land(replace(change, answer="", left_out=""), ctx, on_landed))
    if done["verdict"] == "fix":
        # Its first line says what failed; the tests or the conflict follow it
        why = done["summary"].splitlines()[0]
        facts, said = _not_merged(why, *where), "" if why == done["summary"] else done["summary"]
        said = "\n\n".join(part for part in (said, done["answer"]) if part)
    else:
        facts, said = done["merge"], done["answer"]
    if done["verdict"] != "merged":
        # The folder stays with the work in it, and nothing that would keep it from being tidied away one day
        _hand_over({}, change.caches, change.orig_ws)
        facts = {**facts, "worktree": str(change.root)}
    elif not uncommitted_files(str(change.root)):       # a held-back file the checkout has one of its own for stays here
        remove_worktree({"path": str(change.root), "repo_root": change.orig_ws})
    return facts, said


class _Teller:
    """What a queued merge tells the coordinator, through the mailbox its requests' outcomes go to."""

    def __init__(self, change: _Change, coordinator: str, session: dict, kept: Path | None = None):
        self._change, self._coordinator = change, coordinator
        # Where the change is kept for questions about it (last_change.py)
        self._kept = kept
        self._who = {"session_id": str(session["session_id"]), "task_id": int(session["task_id"])}
        self._lock: Path | None = None
        self._commit = ""
        self._proved: dict[str, Any] = {}

    def _push(self, facts: dict, said: str, if_gone: Path | None = None) -> str | None:
        from modulus.core.resources.runtime.terminal.outcomes import push_merge

        said = "\n\n".join(part for part in (said.strip(), *self._notes(facts)) if part)
        return push_merge(self._coordinator, self._change.branch, facts, said, if_gone=if_gone, **self._who)

    def _notes(self, facts: dict) -> Iterator[str]:
        """How to go on with work that is still on its branch, and where the files left out of the commit are."""
        change = self._change
        if not facts["merged"] and facts.get("branch"):
            bring = f"git merge --squash {change.branch}"
            if change.base:
                # Without the person's uncommitted files it started from. Once the origin branch was merged into it, its
                # commits after them aren't only its own, and one is a merge: then what it changed since both
                own = f"{change.base[:12]}..{change.branch}"
                updated = git(change.orig_ws, "rev-list", "--merges", "-n1", own).stdout.strip()
                bring = (f"git diff --binary {change.since[:12]} {change.branch} | git apply --3way" if updated
                         else f"git cherry-pick --no-commit {own}")
            fine = ("Nothing is wrong with the change: the checkout is in its way. Once that's settled, go on"
                    if str(facts.get("why_not_merged", "")).startswith(PERSON_SIDE) else "To go on")
            yield (f"{fine} with a new request to a worker: it starts from {change.orig_br}, and `{bring}` brings this "
                   f"change in.")
        if change.held:
            listed = ", ".join(f"{name} ({why})" for name, why in change.held.items())
            here = [name for name in change.held if (change.root / name).is_file()]
            yield (f"New files left out of the commit: {listed}. "
                   + (f"In {change.root}, uncommitted: {', '.join(here)}." if here else
                      f"They were copied to {change.orig_ws}, uncommitted, for the person to decide."))

    def queued(self, lock: Path) -> None:
        """It joined the queue: leave what is to be told if this process dies before the merge has ended."""
        self._lock = lock
        problem = self._push(
            _not_merged("the worker's session ended without closing, before its merge did", self._change.branch,
                        str(self._change.root)),
            f"It may have been cut off while it landed: `git log {self._change.orig_br}` shows whether it did, and "
            f"`git stash list` whether uncommitted work in {self._change.orig_ws} was put aside for it.", if_gone=lock)
        if problem:
            raise OSError(problem)

    def landed(self, commit: str) -> None:
        self._commit, self._proved = commit, _proof(self._change.files)
        self._push(self._merged(), "The worker's session ended right after that.", if_gone=self._lock)

    def _merged(self) -> dict:
        return {"merged": True, "branch": self._change.orig_br, "commit": self._commit, **self._proved}

    def ended(self, outcome: tuple[dict, str]) -> None:
        facts, said = outcome
        if self._commit and not facts.get("merged"):
            # Something broke after it landed
            facts, said = self._merged(), f"Then: {facts.get('why_not_merged')}. {said}"
        last_change.settled(self._kept, self._change.branch,
                            {key: value for key, value in facts.items() if key not in ("tests", "files")})
        problem = self._push(facts, said)
        if problem:
            raise OSError(problem)


# A request without this word is merged with no question about it
MENTIONS_COMMIT = re.compile(r"\b(?:un)?commit", re.IGNORECASE)
# The plain orders to leave a change uncommitted, not right after a quotation mark. It stays this short: any other way to
# say it is for the model to read (prompts/code_uncommitted.prompt)
PLAIN_ORDER = re.compile(r"(?<![\"'`\u201c\u2018])\b(?:(?:do\s+not|don['\u2019]?t|without)\s+commit(?:ting)?|"
                         r"leave\s+(?:it|this|them|everything|the\s+changes?)\s+uncommitted)\b", re.IGNORECASE)
UNCOMMITTED_SCHEMA = {"type": "object", "required": ["uncommitted", "leave_out"], "properties": {
    "uncommitted": {"type": "boolean"}, "leave_out": {"type": "array", "items": {"type": "string"}}}}
# Seconds a request waits for the model, and the longest request it's asked about: cutting one could hide the order
UNCOMMITTED_TIMEOUT, UNCOMMITTED_CHARS = 20.0, 20_000
# Starts the reason when what's on the branch was held back in an earlier request
HELD_EARLIER = "work of an earlier request on this branch waits: "
# A request that asks for an earlier request's unmerged work to be merged
ASKS_TO_MERGE = re.compile(r"\bmerge\b", re.IGNORECASE)


def _own_files(orig_br: str, base: str | None) -> list[str]:
    """The files the branch's own commits changed: neither the person's snapshot nor what it merged from the origin."""
    def names(since: str) -> set[str]:
        return set(git_names("diff", "--name-only", "-z", "--no-renames", since) or [])
    changed = names(f"{orig_br}...HEAD")
    return sorted(changed & names(f"{base}..HEAD") if base else changed)


def _read_uncommitted(request: str, changed: list[str]) -> tuple[dict[str, Any], str]:
    """What the cheap model reads in `request` (UNCOMMITTED_SCHEMA), or {} and why there's no answer."""
    from code_tools import permissions
    from modulus.core.resources.agent import running_agent, structured
    from modulus.core.resources.llm.messages import Message

    if len(request) > UNCOMMITTED_CHARS:
        return {}, "the request is too long for it"
    said: list[tuple[dict[str, Any], str]] = []

    def ask() -> None:
        try:
            llm = permissions._get_classifier_llm()
            if llm is None:
                raise ValueError("none is set up")
            prompt = Path(__file__).resolve().parents[2] / "prompts" / "code_uncommitted.prompt"
            asked = json.dumps({"request": request, "changed_files": changed[:200]}, ensure_ascii=False)
            response = llm.chat([Message(role="user", content=asked)], timeout=UNCOMMITTED_TIMEOUT, system=(
                f"{prompt.read_text(encoding='utf-8')}\n{structured.instructions(UNCOMMITTED_SCHEMA)}"))
            if agent := running_agent():
                agent._record_call_cost(llm, response)
            answer, problem = structured.parse_answer(response.text or "", UNCOMMITTED_SCHEMA)
            said.append((answer or {}, problem or ""))
        except Exception as exc:
            said.append(({}, permissions._one_line(str(exc) or type(exc).__name__)))

    # A thread of its own, because the timeout is for one try, and some SDKs make several
    asking = threading.Thread(target=contextvars.copy_context().run, args=(ask,), daemon=True)
    asking.start()
    asking.join(UNCOMMITTED_TIMEOUT)
    return said[0] if said else ({}, f"no answer within {UNCOMMITTED_TIMEOUT:g} seconds")


def _hold_branch(branch: str, why: str) -> None:
    """
    Keep with the branch why its work isn't to be merged until "merge it", for the next requests that carry on from it, or
    forget it (""). It's in git's settings of the branch, which go when the branch is deleted.
    """
    key = f"branch.{branch}.modulusheld"
    args = [key, why.removeprefix(HELD_EARLIER)] if why else ["--unset-all", key]
    for _ in range(20):
        if _run(["git", "config", *args], 10)[0] in ((0,) if why else (0, 5)):     # 5: there was none
            return
        time.sleep(0.1)     # another git command has the settings locked
    raise RuntimeError(f"git config {key} couldn't be written, so it can't be kept that this work isn't to be merged")


def _stays_uncommitted(request: str, changed: list[str]) -> tuple[str, str]:
    """
    Where the change of `request` (the files `changed`) stays instead of being merged, and why: "tree", uncommitted in the
    person's checkout, when that's asked or the likelier reading, "branch" when it isn't, or "" to merge it. The check and
    the merge go by one answer of the model, which is asked again only about files it hasn't seen. There's no reason when
    it's clear. Work an earlier request left on the branch keeps it all there until a request says "merge it".
    """
    if says_to_merge(request.partition(EARLIER_REQUEST)[0], "", ""):
        return "", ""
    code, held = _run(["git", "config", "--get", f"branch.{_current_branch()}.modulusheld"], 10)
    merged = ("branch", HELD_EARLIER + held.strip()) if code == 0 else ("", "")
    if not MENTIONS_COMMIT.search(request):
        return merged
    read = _baseline.setdefault(workspace(), {}).setdefault("uncommitted", {})
    if request not in read or not read[request][0].issuperset(changed):
        read[request] = set(changed), _read_uncommitted(request, changed)
    (answer, problem), ordered = read[request][1], bool(PLAIN_ORDER.search(request))
    names = [name.strip("`\"' ").removeprefix("./") for name in answer.get("leave_out", [])]
    if any(f"/{path}".endswith(f"/{name}") or name.endswith("/") and f"/{name}" in f"/{path}"
           for name in names if name for path in changed):
        return "tree", ""
    stays = answer.get("uncommitted", ordered)
    if answer and (stays == ordered or names and not stays):    # an order about other files isn't about the change
        return ("tree", "") if stays else merged
    if not answer:
        why = f"the request mentions committing, and no model could tell whether the change may be committed ({problem})"
    elif ordered:
        why = "the request seems to say not to commit, but a model read it as not meaning this change"
    else:
        why = "a model read the request as asking not to commit this change"
    return "tree" if stays else "branch", why


def judge_commit(case: dict[str, Any]) -> dict[str, Any]:
    """For evals/uncommitted.toml: "allow" when a change to the case's `path` would be merged after its request, else "ask"."""
    from modulus.core.resources.agent import Agent, Request, answering

    _baseline.pop(workspace(), None)
    agent = Agent("uncommitted", None)  # type: ignore[arg-type]    # never runs: the model's cost is charged to it
    with answering(Request(case["request"]), agent):
        where, why = _stays_uncommitted(case["request"], [case["path"]])
    return {"decision": "ask" if where else "allow", "reason": why or "it's clear", "cost": agent.budget.spent}


def _leave_uncommitted(answer: str, branch: str, orig_ws: str, orig_br: str, base: str | None, why: str,
                       held: dict[str, str], caches: list[str]) -> tuple[str, dict]:
    """
    Apply the branch's change to the person's working tree, uncommitted, as the request asked (or may have: `why`): the
    answer, and what became of the work (see _not_merged).
    """
    from modulus.core.worktree import apply_flow_branch

    files, error = apply_flow_branch(orig_ws, orig_br, branch, base)
    if error:
        return (f"{answer}\n\nYou asked not to commit, and putting the change in your working tree failed: {error}. "
                f"It's kept on branch {branch}."), _not_merged(
                    f"the request said not to commit, and applying it to the checkout failed: {error}", branch)
    _hand_over(held, caches, orig_ws)
    _run(["git", "checkout", "-q", "--detach"], 30)
    _run(["git", "-C", orig_ws, "branch", "-D", branch], 30)
    names = ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else "")
    note = f"Left in your working tree, uncommitted, as you asked: {names or 'no files'}."
    if why:
        git_there = f"git -C {shlex.quote(orig_ws)}"
        note += (f" That's the likelier reading, but not certain: {why}. To commit it, run "
                 f"`{git_there} add -- {shlex.join(files)} && {git_there} commit`.")
    return (f"{answer}\n\n{note}" if answer else note,
            _not_merged("applied uncommitted to the checkout, as the request asked" + (f" (not certain: {why})" if why else ""),
                        worktree=orig_ws))


# How merge_flow_branch starts a refusal that comes from the person's checkout rather than from the change
PERSON_SIDE = ("Origin checkout (", "Could not stash", "Uncommitted changes in", "The change needs your uncommitted files")


def _hand_over(files: dict[str, str], caches: list[str], origin: str) -> list[str]:
    """
    Move files left out of the commit into the person's working tree (never over a file of theirs), and delete
    the caches: the worktree is then clean, so it isn't kept for unfinished work.
    """
    root, moved = workspace(), []
    for rel in files:
        target = Path(origin) / rel
        if target.exists() or not (root / rel).is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(root / rel), target)
        moved.append(rel)
    for rel in caches:
        (root / rel).unlink(missing_ok=True)
    return moved


def _asks_before_merging() -> bool:
    return (_var("MERGE_APPROVAL") or "off").lower() == "ask"


def _merge_decision(branch: str, origin_branch: str, since: str) -> tuple[str, str] | None:
    """
    With MERGE_APPROVAL = "ask", the person decides before a change merges into their branch: None to merge,
    ("kept", why) to leave it on its branch, or ("fix", their words) for the lead to act on. With no one to ask,
    it stays on its branch rather than merging unseen.
    """
    from modulus.core.resources.human import NoOneToAsk

    if not _asks_before_merging():
        return None
    stat = _run(["git", "diff", "--stat", f"{since}..HEAD"], 30)[1].strip()
    keep = (f"Left on branch {branch}, not merged into {origin_branch}. Look at it with `git diff "
            f"{origin_branch}...{branch}`, and merge it with `git merge {branch}`.")
    try:
        choice = ask_user(f"Merge these changes into {origin_branch}?\n\n{_clip_middle(stat, 3000)}",
                          ["merge", "keep it on its branch"])
    except NoOneToAsk:
        return ("kept", keep)
    picked = choice.strip().lower()
    if picked == "merge":
        return None
    if picked.startswith("keep"):
        return ("kept", keep)
    return ("fix", choice.strip())


def give_up(text: str, ctx) -> str:
    """
    Flow step when the rounds of fixing run out. A person watching decides: keep going, leave the failures
    as known issues, or stop; their own words go to the lead agent with another set of rounds. With nobody
    to ask it stops. JSON with "verdict" ("continue", "known" or "stopped"), and for "stopped" the "answer":
    why, and the branch keeping the work.
    """
    from modulus.core.resources.human import can_ask_now

    lead = (ctx.outputs.get("lead") or "") if ctx is not None else ""
    branch = _run(["git", "branch", "--show-current"], 10)[1].strip() if _is_git() else ""
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        data = {}
    failures: list[str] = []    # noqa: F811  (the import is for code.py)
    if isinstance(data, dict) and (data.get("summary") or data.get("command")):
        details = (f"The checks still fail after every round of fixing (`{data.get('command') or 'check'}`): "
                   f"{data.get('summary') or ''}")
        failures = [str(f) for f in data.get("new_failures") or []]
        if failures:
            details += "\n\nNew failures:\n" + "\n".join(f"- {f}" for f in failures[:20])
            if len(failures) > 20:
                details += f"\n- and {len(failures) - 20} more"
        # The summary says why; they can be left as known issues like the new ones
        failures += [str(f) for f in data.get("not_compared") or []]
    else:
        data = {}
        details = "The flow reached its round limit before the changes could be checked and merged."
    if ctx is not None and can_ask_now():
        more, known, stop = "keep fixing", "leave them as known issues and carry on", "stop here"
        said = ask_user(f"{details}\n\nKeep going?", [more, known, stop] if failures else [more, stop]).strip()
        if failures and said == known:
            _baseline.setdefault(workspace(), {})["known"] = sorted(_known() | set(failures))
            ctx.more_rounds()
            return json.dumps({"verdict": "known", "known_issues": failures})
        if said.lower().rstrip(".!") not in ("", "no", "stop", stop):
            ctx.more_rounds()
            note = "The person was asked and wants you to keep going."
            if said != more:
                note = f"The person was asked how to go on, and said: {said}"
            return json.dumps({**data, "verdict": "continue", "note": note})
    failing = " ".join(str(data.get("summary") or "").split())[:500]
    facts = _not_merged(("the checks still fail" + (f": {failing}" if failing else "")) if data else
                        "the rounds of fixing ran out before it could be checked and merged", branch)
    changed = changed_files_since_baseline() or []
    note_outside(changed)
    _tell_merge(ctx, {**facts, **_proof(changed)})
    _keep_change(ctx, facts)
    where = f"on branch `{branch}`" if branch else "in the workspace"
    parts = [lead, "---", details, f"The changes were kept {where} (`git diff` shows them), and your next message "
                                   f"here carries on from them. Tell me how to proceed.",
             rewind.outside_note()]
    return json.dumps({"verdict": "stopped", "answer": "\n\n".join(p for p in parts if p)})


def merge_to_origin() -> str:
    """
    Merge the current isolated flow branch into the user's origin branch and delete the flow branch.
    Serializes merges across concurrent sessions and /parallel tasks, and safely stashes/restores
    uncommitted changes in the origin checkout. Commit your tested changes on the flow branch first.
    """
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE
    from modulus.core.resources.flow import merge_flow_branch

    orig_ws = ORIGIN_WORKSPACE.get()
    orig_br = ORIGIN_BRANCH.get()
    if not orig_ws or not orig_br:
        return "Not running in an isolated flow worktree; nothing to merge."
    if not _is_git():
        return "Workspace is not a git repository."
    if why := on_hold():
        return f"Not merged: {why}. It stays on its branch."
    branch = _run(["git", "branch", "--show-current"], 10)[1].strip()
    if branch == orig_br:
        return f"Current branch ({branch}) is not a separate flow branch."
    status = _run(["git", "status", "--porcelain"], 30)[1].strip()
    if status:
        return "Uncommitted changes remain in the flow worktree; commit them before calling merge_to_origin."
    if not branch:
        # A detached HEAD (after merging main in, or a review round) holds commits no branch points at:
        # give them a branch so they're merged and never lost.
        sha = _run(["git", "rev-parse", "--short", "HEAD"], 10)[1].strip()
        branch = f"modulus/detached-{sha}"
        code, out = _run(["git", "checkout", "-b", branch], 30)
        if code != 0:
            return f"Could not put the detached HEAD on a branch: {out.strip()}"
    ok, msg = merge_flow_branch(orig_ws, orig_br, branch, worktree=str(workspace()), verify=_verify_merged,
                                base=ORIGIN_BASE.get())
    flaky = _flaky_note()
    return (msg if ok else f"Merge failed: {msg}") + (f"\n\n{flaky}" if flaky else "")
