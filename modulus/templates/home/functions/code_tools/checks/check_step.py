# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The flow's check step: the tests and static checks on a change, compared with before it, whether a reviewer reads it,
and the evidence of it for the answer.
"""

import json
import shlex
from typing import Any

from code_tools.checks import impact
from code_tools.checks.choosing_tests import (
    _changed_first,
    _files_of,
    _first_look,
    _rule_tests,
    _selection,
    _tests_changed_since,
    _with_rules,
)
from code_tools.checks.running_tests import (
    PYTEST_VERBOSE,
    RELATED_TIMEOUT,
    _before,
    _cached_targeted_run,
    _known,
    _many_tests,
    _never_ran,
    _not_compared,
    _parallel,
    _test_run,
    _tests_fact,
    _why_not_compared,
    test_command,
)
from code_tools.checks.static_checks import _run_static_checks
from code_tools.checks.weakened_tests import _test_weakening
from code_tools.git import last_change
from code_tools.git.change_report import _current_branch, _keep_change, _not_merged
from code_tools.git.change_since import (
    _code_change_size,
    _files_tree,
    _numstat,
    _review_diff,
    changed_files_since_baseline,
    changes_since_baseline,
    code_lines_since_baseline,
    is_doc_file,
    is_test_file,
)
from code_tools.git.commit_intent import _full_run_at_merge
from code_tools.git.commit_step import _unfold_leftovers
from code_tools.routing import _findings_before
from code_tools.state import _baseline, _is_git, _json, _passed_related, _results, _run, _tree_state, _var, workspace
from code_tools.stopping import _watch_step

# Changes of at least this many lines, tests not counted, are reviewed before the code agent reports (REVIEW_LINES
# in [vars]; 0: never), at most REVIEW_ROUNDS times per request: after that the tests decide, since each review
# costs a slow, careful model's turns and later rounds tend to find smaller things
REVIEW_LINES = 60
REVIEW_ROUNDS = 1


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
    baseline: the files it was on and its result), until one of these runs or the merge's doesn't pass. The files in
    RULE_TESTS run with all of these, unless the whole suite follows here.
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
    rules, not_there = _rule_tests()
    if not files and not (at_merge and rules):
        return left_to_merge("no tests found for the changed files") if at_merge else None
    # Passing tests settle only a change they fully cover; else they're a first look and the whole suite decides
    trusted = trusted and bool(files) and (gap is None or (_var("TEST_SCOPE") or "").strip().lower() == "related")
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
            if not revised and not rules:
                base["first_look"] = look
                return left_to_merge(f"no tests run on the revised files: no test file was added or changed since the "
                                     f"first look; {earlier}")
            files = revised
    which = "only the test files changed since the first look" if earlier else "the changed modules' tests"
    if rules and (at_merge or trusted):
        which = f"{which} and those in RULE_TESTS" if files else "those in RULE_TESTS, as no others were found to run"
    else:
        rules, not_there = [], ""
    left_out, counts = not_there, {}
    if at_merge:
        counts = impact.test_counts(workspace())
    if at_merge and not earlier:
        picked = _changed_first(files, paths) if trusted else _first_look(files, paths, counts, recorded)
        picked = _with_rules(picked, rules)
        if others := len(set(files) - set(_files_of(picked))):
            # related_selection stops at RELATED_MAX files, so there may be more than it lists
            more = "at least " if len(files) >= impact.RELATED_MAX else ""
            left_out += f"; {more}{others} more test file(s) the change can affect weren't run"
        files = picked
    else:
        files = _with_rules(files, rules)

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
    which = f"{which}: {', '.join(files)}{f'{not_there}; {earlier}' if earlier else left_out}"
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
# A quick change of at least this many lines of code that no test came with goes back to its agent for one
UNTESTED_LINES = 5
# How often a quick change goes back to its agent, each time for something else
QUICK_AGAIN = 2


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
    reported = _back_to_quick(_check(text, ctx), ctx)
    _record_evidence(reported)
    changed = not str(_json(reported).get("summary") or "").startswith("no files changed")
    if changed and last_change.file_of(ctx) is not None:
        _keep_change(ctx, _not_merged("the request was still being checked when this was noted", _current_branch()), reported)
    return reported


def _back_to_quick(reported: str, ctx) -> str:
    """
    The first time a quick change doesn't pass, its own agent gets it back ("again") rather than the lead: what's wrong is
    mostly small (a forgotten header, an import), and a lead starts from nothing, on a model many times the price. The
    same checks decide on the next try. What fails the same way again goes to the lead; something else comes back once
    more, because a check hides what the ones after it would have found (no tests run while the linter complains).
    """
    report = _json(reported)
    before = _baseline.setdefault(workspace(), {})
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
    if result.get("unfinished") or _never_ran(result):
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
        from code_tools.git.update_branch import unfinished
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
    # Git couldn't say, or there's no commit yet to compare with: then the whole suite tells, rather than the tests of
    # the files it did name
    unknown = files is None and bool(before.get("state"))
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
    old, why_not_all = _findings_before(before) if found else ([], "")
    new_check = sorted(found - set(old))
    unfinished = sorted(set(static["unfinished"]) - _known())
    if new_check or unfinished:
        _baseline.setdefault(root, {}).pop("checked_state", None)
        summary = f"{len(new_check)} new static check finding(s)"
        if why_not_all:
            summary = (f"{len(new_check)} static check finding(s); it can't be told which were there before the change "
                       f"({why_not_all})")
        if unfinished:
            untold = f"it can't be told whether the static checks pass: {'; '.join(unfinished)}"
            summary = f"{summary}; {untold}" if new_check else untold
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
        if unfinished:
            report["not_compared"] = unfinished
        if new_check and ctx is not None and ctx.step == "check_quick":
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
    summary = _never_ran(result) or result["summary"]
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
    if passed and ctx is not None and ctx.step in ("check", "check_quick"):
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
        # A cheaper agent's change in many places is where one of them is wrong and no test says so
        spread = ctx.step == "check_quick" and _code_change_size()[1] > SMALL_CHANGE_FILES
        needs_review = bool(test_changes) or (
            bool(threshold) and bool(diff) and (spread or code_lines_since_baseline() >= threshold)
        )
        if ctx.step == "check_quick" and diff and code_lines_since_baseline() >= UNTESTED_LINES \
                and not any(is_test_file(name) for name in files or []):
            report["untested"] = True
        if needs_review and diff and reviews < int(_var("REVIEW_ROUNDS") or REVIEW_ROUNDS):
            _baseline.setdefault(root, {})["reviews"] = reviews + 1
            # A change this size (or one that weakens tests) is read by the reviewer before the code agent reports
            # it, with the diff in hand: reading it with tools would cost turns, each resending everything
            report["verdict"] = "review"
            report["what_the_code_said"] = (ctx.outputs.get("lead") or ctx.outputs.get("quick") or "")[:3000]
            report["diff"] = _review_diff(diff, new_files)
    if not passed and ctx is not None and ctx.step == "check_quick":
        report["note"] = ("The quick agent's change (still in the working tree) makes these tests fail. Take over: "
                          "check its change with git diff, then fix or redo it. What it said: "
                          + (ctx.outputs.get("quick") or "")[:1500])
    return json.dumps(report)
