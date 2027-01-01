# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The flow's check step: the tests and static checks on a change, compared with before it, and whether a reviewer reads it
or its own agent gets it back.
"""

import json
from typing import Any

from code_tools.checks.evidence import record_evidence
from code_tools.checks.related_run import SMALL_CHANGE_FILES, related_tests_settle, run_related
from code_tools.checks.running_tests import (
    known_failures,
    not_compared,
    results_before,
    suite_result,
    tests_fact,
    why_never_ran,
    why_not_compared,
)
from code_tools.checks.static_checks import run_static_checks
from code_tools.checks.weakened_tests import find_weakening
from code_tools.git import last_change
from code_tools.git.change_report import current_branch, keep_change, not_merged
from code_tools.git.change_since import (
    changed_files_since_baseline,
    changes_since_baseline,
    code_change_size,
    code_lines_since_baseline,
    files_tree,
    is_doc_file,
    is_test_file,
    review_diff,
)
from code_tools.git.commit_intent import full_run_at_merge
from code_tools.git.commit_step import unfold_leftovers
from code_tools.routing import findings_before
from code_tools.state import (
    baselines,
    is_git,
    loads_dict,
    passed_related,
    project_var,
    run_program,
    suite_results,
    tree_state,
    workspace,
)
from code_tools.stopping import watch_step

# Changes of at least this many lines, tests not counted, are reviewed before the code agent reports (REVIEW_LINES
# in [vars]; 0: never), at most REVIEW_ROUNDS times per request: after that the tests decide, since each review
# costs a slow, careful model's turns and later rounds tend to find smaller things
REVIEW_LINES = 60
REVIEW_ROUNDS = 1
# A quick change of at least this many lines of code that no test came with goes back to its agent for one
UNTESTED_LINES = 5
# How often a quick change goes back to its agent, each time for something else
QUICK_AGAIN = 2


def check(text: str, ctx) -> str:
    """
    The check step (see _check); what it found is kept for the answer's evidence (see evidence.py), and the change so far
    for questions about it: a request that's stopped after this never gets to the merge.
    """
    reported = _back_to_quick(_check(ctx), ctx)
    record_evidence(reported)
    changed = not str(loads_dict(reported).get("summary") or "").startswith("no files changed")
    if changed and last_change.file_of(ctx) is not None:
        keep_change(ctx, not_merged("the request was still being checked when this was noted", current_branch()), reported)
    return reported


def _back_to_quick(reported: str, ctx) -> str:
    """
    The first time a quick change doesn't pass, its own agent gets it back ("again") rather than the lead: what's wrong is
    mostly small (a forgotten header, an import), and a lead starts from nothing, on a model many times the price. The
    same checks decide on the next try. What fails the same way again goes to the lead; something else comes back once
    more, because a check hides what the ones after it would have found (no tests run while the linter complains).
    """
    report = loads_dict(reported)
    before = baselines.setdefault(workspace(), {})
    # A change that passes goes to the reviewer when it's large; one that also changes tests, once its agent has looked
    failed = report.get("verdict") == "fix" and report.get("note") and not report.get("cut_short")
    wrong_with = "fails" if failed else "test_changes" if report.get("test_changes") else "untested" if report.get("untested") else ""
    problems = {wrong_with, *(report.get("new_failures") or [])} - {""}
    again = before.setdefault("quick_again", [])        # what it was sent back for so far
    if getattr(ctx, "step", "") != "check_quick" or not problems or len(again) >= QUICK_AGAIN \
            or any((problems - {"fails"} or problems) & set(earlier) for earlier in again):
        return reported
    again.append(sorted(problems))
    if report["verdict"] == "review":
        before["reviews"] -= 1      # not yet
        for told in ("what_the_code_said", "diff"):
            report.pop(told, None)
    if not failed and not report.get("test_changes"):
        return json.dumps({**report, "verdict": "again", "note": (
            "This is your change, still in the working tree. The tests pass, but none came with it. Add one that fails without "
            "the change, for each place it had to be made, or say in your reply why none is possible. Look again whether every "
            "edit is where it belongs. Then reply with what the whole change does and how you checked it: this reply is what "
            "the person reads.")})
    wrong = ("it weakened tests (test_changes): restore them, unless the request asks for that" if report.get("test_changes")
             else "it doesn't pass (new_failures, output)")
    return json.dumps({**report, "verdict": "again", "note": (
        f"This is your change, still in the working tree, and {wrong}. Fix what's wrong with it, without starting over. When "
        "that takes more than a small correction, reply starting with \"ESCALATE:\". Otherwise reply with what the whole "
        "change does and how you checked it: this reply is what the person reads.")})


def _check(ctx) -> str:
    """
    After a change: run the tests if any file changed, and compare with the baseline. JSON with "passed": true
    when nothing fails that didn't fail before (or nothing changed), and what failed otherwise.
    """
    quick_route = getattr(ctx, "step", "") == "check_quick"
    if quick_route and (cut := _cut_short(ctx, "quick")):
        # Not finished, so there's nothing to test yet
        ctx.notice(f"The lead agent takes over, because the quick agent was cut short: {cut}")
        return json.dumps({"passed": False, "command": None, "summary": f"the quick agent was cut short: {cut}",
                           "new_failures": [], "verdict": "fix", "cut_short": True, "note": (
                               "The quick agent had to stop before it was finished; its change so far is in the working tree, "
                               "and no tests ran on it. Take over: check it with git diff, and do what's left of the "
                               "request. What it said: " + (ctx.outputs.get("quick") or "")[:3000])})
    watch_step(ctx)
    # A resumed run's leftover work, committed when its worktree closed, is part of the change: back in the working
    # tree it is checked as changed (a clean tree would look like nothing changed) and committed with a real message
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH
    origin = ORIGIN_BRANCH.get()
    if origin:
        unfold_leftovers(ORIGIN_BASE.get() or origin)
        from code_tools.git.update_branch import unfinished
        waiting = unfinished()
        if waiting:
            return json.dumps({"passed": False, "command": "update_branch", "summary": waiting, "new_failures": [],
                               "verdict": "fix"})
    before = baselines.setdefault(workspace(), {})
    # What an earlier round's check left to the merge, or ran in full, was about other files
    before.pop("full_run_due", None)
    before.pop("full_tree", None)
    before.pop("tests_run", None)
    if before.pop("merge_tests", {}).get("status", "passed") != "passed":
        # The whole suite found what the first look hadn't: the next check looks at all of it again
        before.pop("first_look", None)
    state = tree_state()
    changed = run_program(["git", "-c", "core.quotePath=false", "status", "--porcelain"], 30)[1].splitlines() if state else []
    if state and before.get("state") == state:
        return _nothing_to_test("no files changed", before, state, [])
    files = changed_files_since_baseline()
    # Git couldn't say, or there's no commit yet to compare with: then the whole suite tells, rather than the tests of
    # the files it did name
    unknown = files is None and bool(before.get("state"))
    if state and before.get("state") and not files and not unknown:
        # HEAD or index changed (e.g. a git commit) without changing any working-tree file contents
        return _nothing_to_test("no files changed since baseline", before, state, changed)
    # Until some run
    before["tests_run"] = tests_fact("none")
    if files and all(is_doc_file(f) for f in files):
        # Documentation only: no test can fail because of it, and a reviewer on the strong tier would cost
        # more than the change did
        return _nothing_to_test(f"only documentation changed ({', '.join(files[:10])}): tests and review skipped", before, state,
                                changed)
    branch = run_program(["git", "branch", "--show-current"], 10)[1].strip() if is_git() else ""
    static = run_static_checks(changed_files=files)
    if report := _new_static_findings(static, before, changed, branch):
        if quick_route and report["new_failures"]:
            report["note"] = _take_over(ctx, "introduced static check findings")
        return json.dumps(report)
    # Only a flow with a merge step can leave the whole suite to it
    at_merge = getattr(ctx, "step", "") in ("check", "check_quick") and full_run_at_merge(ctx, files or [])
    result = None
    if not unknown and (project_var("TEST_SCOPE") or "auto").strip().lower() != "full":
        result = run_related(changed, trusted=related_tests_settle(quick_route), at_merge=at_merge)
    full = result is None
    if result is None:
        result = _run_whole_suite(before, state, files_tree() if origin and state else "")
    before["full_run_due"] = bool(result.get("due"))
    notes = f"; {'; '.join(static['notes'])}" if static["notes"] else ""
    if result["command"] is None:
        return _nothing_to_test(result["summary"] + notes, before, state, changed)
    passed, new, undecided = _new_failures(result, related=not full)
    before["tests_run"] = result.get("tests") or tests_fact("full" if full else "related", result, passed)
    summary = why_never_ran(result) or result["summary"]
    if passed and result["failing"]:
        summary += "; nothing that fails is new"
    if undecided:
        summary += f"; {why_not_compared(undecided)}"
    # A pass has output only when it was left to the merge because the tests ended without saying what failed
    output = (result.get("ending", "") if result.get("due") else "") if passed else result["output"]
    report = {"passed": passed, "command": result["command"], "summary": summary + notes, "new_failures": new,
              "changed": changed[:50], "branch": branch, "output": output}
    if any(undecided):
        report["not_compared"] = sorted(undecided)
    report["verdict"] = "done" if passed else "fix"
    if passed:
        if state:
            # Re-read after tests run so test-generated artifacts (e.g. __pycache__) don't trigger a spurious recheck
            before["checked_state"] = tree_state() or state
        if getattr(ctx, "step", "") in ("check", "check_quick"):
            # Fewer tests than at the baseline means something only when all of them ran
            _add_review(report, ctx, before, files or [], result.get("test_count") if full else None)
    else:
        before.pop("checked_state", None)
        before.pop("first_look", None)
        if quick_route:
            report["note"] = _take_over(ctx, "makes these tests fail")
    return json.dumps(report)


def _cut_short(ctx, step: str) -> str:
    """Why a step's agent had to stop before it was finished, in words; "" when it ended by itself."""
    from modulus.core.resources.agent import CUT_SHORT

    last = next((entry for entry in reversed(getattr(ctx, "trace", None) or []) if entry.get("step") == step), {})
    return CUT_SHORT.get(last.get("cut_short") or "", "")


def _nothing_to_test(why: str, before: dict[str, Any], state: str, changed: list[str]) -> str:
    """The check's report on a change that passes without a test: it's checked as it is now."""
    if state:
        before["checked_state"] = state
    return json.dumps({"passed": True, "summary": why, "changed": changed[:50], "verdict": "done"})


def _take_over(ctx, problem: str) -> str:
    """What the lead is told of a quick change that it gets because of this problem."""
    return (f"The quick agent's change (still in the working tree) {problem}. Take over: check its change with git diff, then "
            f"fix or redo it. What it said: {(ctx.outputs.get('quick') or '')[:1500]}")


def _new_static_findings(static: dict[str, Any], before: dict[str, Any], changed: list[str], branch: str) -> dict[str, Any] | None:
    """The check's report when the static checks found what wasn't there before the change, or couldn't tell; else None."""
    found = set(static["findings"]) - known_failures()
    old, why_not_all = findings_before(before) if found else ([], "")
    new = sorted(found - set(old))
    unfinished = sorted(set(static["unfinished"]) - known_failures())
    if not new and not unfinished:
        return None
    before.pop("checked_state", None)
    summary = f"{len(new)} new static check finding(s)"
    if why_not_all:
        summary = (f"{len(new)} static check finding(s); it can't be told which were there before the change "
                   f"({why_not_all})")
    if unfinished:
        untold = f"it can't be told whether the static checks pass: {'; '.join(unfinished)}"
        summary = f"{summary}; {untold}" if new else untold
    if static["notes"]:
        summary += f" ({'; '.join(static['notes'])})"
    report = {"passed": False, "command": "; ".join(static["commands"]), "summary": summary, "new_failures": new,
              "changed": changed[:50], "output": static["output"], "branch": branch, "verdict": "fix"}
    if unfinished:
        report["not_compared"] = unfinished
    return report


def _run_whole_suite(before: dict[str, Any], state: str, tree: str) -> dict:
    """The whole suite's result, without the files that passed on this state already."""
    key = (workspace(), state)
    passed_files, count, counts = passed_related.get(key) or (None, None, None)
    result = suite_result(skip_files=passed_files, skipped_count=count, skipped_counts=counts)
    if result["command"] is not None:
        # The merge relies on this run only for exactly these files: not if they changed while it waited its turn
        before["full_tree"] = tree if suite_results.get(key) is result else ""
    return result


def _new_failures(result: dict, related: bool = False) -> tuple[bool, list[str], dict[str, str]]:
    """
    Whether a test run is a pass for the change, the tests failing in it that didn't before (see results_before), and those that
    couldn't be compared, with the reason: they don't let the change pass either.
    """
    if result["ok"]:
        return True, [], {}
    if result.get("unfinished") or why_never_ran(result):
        return False, [], {}
    if (project_var("TEST_BASELINE") or "true").lower() == "false":
        # Nothing to compare with: every failure counts
        new = sorted(set(result["failing"]) - known_failures())
        return not new and bool(result["failing"]), new, {}
    before = results_before(result["failing"], related)
    left = set(result["failing"]) - set(before.get("failing", [])) - known_failures()
    undecided = not_compared(left if result["failing"] else [""], before)
    new = sorted(left - set(undecided))
    # Without names for what failed (not pytest), only a run that failed before too is a pass
    return not left and (bool(result["failing"]) or before.get("ok") is False), new, undecided


def _add_review(report: dict[str, Any], ctx, before: dict[str, Any], files: list[str], test_count: int | None) -> None:
    """Add to a passing check's report what the reviewer has to know of the change, and whether it reads it."""
    diff, new_files, lines = changes_since_baseline()
    if diff:
        report.update(changed_lines=lines, diff_command=diff, new_files=new_files)
    test_changes = find_weakening(diff, before.get("test_count"), test_count)
    if test_changes:
        report["test_changes"] = test_changes
    if not diff:
        return
    code_lines = code_lines_since_baseline()
    if ctx.step == "check_quick" and code_lines >= UNTESTED_LINES and not any(is_test_file(name) for name in files):
        report["untested"] = True
    threshold = int(project_var("REVIEW_LINES") or REVIEW_LINES)
    # A cheaper agent's change in many places is where one of them is wrong and no test says so
    spread = ctx.step == "check_quick" and code_change_size()[1] > SMALL_CHANGE_FILES
    reviews = before.get("reviews", 0)
    if (test_changes or threshold and (spread or code_lines >= threshold)) \
            and reviews < int(project_var("REVIEW_ROUNDS") or REVIEW_ROUNDS):
        before["reviews"] = reviews + 1
        # A change this size (or one that weakens tests) is read by the reviewer before the code agent reports
        # it, with the diff in hand: reading it with tools would cost turns, each resending everything
        report["verdict"] = "review"
        report["what_the_code_said"] = (ctx.outputs.get("lead") or ctx.outputs.get("quick") or "")[:3000]
        report["diff"] = review_diff(diff, new_files)
