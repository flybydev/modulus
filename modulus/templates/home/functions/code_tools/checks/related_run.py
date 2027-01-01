# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The check's run of the changed modules' own tests (which ones: choosing_tests.py), and what their result settles: the
change, a first look before the merge's run of the whole suite, or nothing, and then the whole suite runs here.
"""

import shlex
from typing import Any

from code_tools.checks import impact
from code_tools.checks.choosing_tests import (
    changed_first,
    files_of_tests,
    first_look,
    rule_tests,
    selected_tests,
    tests_changed_since,
    with_rule_tests,
)
from code_tools.checks.running_tests import (
    PYTEST_VERBOSE,
    RELATED_TIMEOUT,
    cached_targeted_run,
    known_failures,
    many_tests,
    not_compared,
    parallel_option,
    results_before,
    test_command,
    tests_fact,
    why_not_compared,
)
from code_tools.git.change_since import changed_files_since_baseline, code_change_size, files_tree
from code_tools.state import baselines, passed_related, project_var, suite_results, tree_state, workspace

# TEST_SCOPE "auto": a change of at most this many lines of code (tests and docs not counted), in at most
# SMALL_CHANGE_FILES files, is settled by its modules' own tests when they pass and reach every changed module: it lands
# without a run of the whole suite unless the origin branch moved. Any other change gets one
SMALL_CHANGE_LINES = 40
SMALL_CHANGE_FILES = 3


def related_tests_settle(quick_route: bool) -> bool:
    """
    Whether a change's own tests, when they pass, are enough (TEST_SCOPE): "full" never, "related" always,
    "auto" (the default) for the quick route and for any small change. The whole suite runs otherwise, at the merge
    when it can (see full_run_at_merge).
    """
    scope = (project_var("TEST_SCOPE") or "auto").strip().lower()
    if scope == "full":
        return False
    if scope == "related" or quick_route:
        return True
    lines, files = code_change_size()
    return lines <= int(project_var("SMALL_CHANGE_LINES") or SMALL_CHANGE_LINES) and files <= SMALL_CHANGE_FILES


def run_related(changed: list[str], trusted: bool = False, at_merge: bool = False) -> dict | None:
    """
    The changed modules' own tests first, when the suite is pytest and hasn't run on these files yet: a
    change that breaks them is sent back in seconds instead of after the whole suite. Returns their
    result when they show new failures, else None (the whole suite runs as usual). With `trusted` (the
    quick route: a small, clearly specified change), passing tests settle it: a whole suite can take
    minutes for a change that took seconds. With `at_merge` the merge runs the whole suite, so what these tests
    don't settle is left to it ("due" in the result) rather than run here as well: they stop at RELATED_TIMEOUT, a run
    cut short settles nothing, and when they couldn't settle the change only the nearest run (see first_look). Once
    such a first look has passed, the check of a revision runs only the test files changed since ("first_look" in the
    baseline: the files it was on and its result), until one of these runs or the merge's doesn't pass. The files in
    RULE_TESTS run with all of these, unless the whole suite follows here.
    """
    command = test_command()
    state = tree_state()
    if not command or not state or (workspace(), state) in suite_results:
        return None
    if "pytest" not in command:
        return _left_to_merge(command, "no tests run by the check (picking a change's own needs pytest)") if at_merge else None
    paths = [line[3:].split(" -> ")[-1].strip().strip('"') for line in changed if len(line) > 3]
    # What the agent committed on the branch isn't in git's status
    paths += [name for name in changed_files_since_baseline() or [] if name not in paths]
    files, gap, recorded = selected_tests(paths)
    rules, not_there = rule_tests()
    if not files and not (at_merge and rules):
        return _left_to_merge(command, "no tests found for the changed files") if at_merge else None
    # Passing tests settle only a change they fully cover; else they're a first look and the whole suite decides
    trusted = trusted and bool(files) and (gap is None or (project_var("TEST_SCOPE") or "").strip().lower() == "related")
    if not trusted and not at_merge and len(files) >= impact.RELATED_MAX:
        # A module most of the suite imports: its tests take nearly as long as the whole suite, which runs anyway
        return None
    base = baselines.setdefault(workspace(), {})
    look, tree, earlier = base.pop("first_look", None), "", ""
    if at_merge and not trusted:
        tree = files_tree()
        revised = tests_changed_since(look["tree"], tree) if look and tree else None
        if look and tree == look["tree"]:
            base["first_look"] = look
            return look["result"]
        if look and revised is not None:
            earlier = f"before the revision, the first look passed: {look['said']}"
            if not revised and not rules:
                base["first_look"] = look
                return _left_to_merge(command, f"no tests run on the revised files: no test file was added or changed since "
                                               f"the first look; {earlier}")
            files = revised
    which = "only the test files changed since the first look" if earlier else "the changed modules' tests"
    if rules and (at_merge or trusted):
        which = f"{which} and those in RULE_TESTS" if files else "those in RULE_TESTS, as no others were found to run"
    else:
        rules, not_there = [], ""
    left_out = not_there
    counts = impact.test_counts(workspace()) if at_merge else {}
    if at_merge and not earlier:
        picked = changed_first(files, paths) if trusted else first_look(files, paths, counts, recorded)
        picked = with_rule_tests(picked, rules)
        if others := len(set(files) - set(files_of_tests(picked))):
            # related_selection stops at RELATED_MAX files, so there may be more than it lists
            more = "at least " if len(files) >= impact.RELATED_MAX else ""
            left_out += f"; {more}{others} more test file(s) the change can affect weren't run"
        files = picked
    else:
        files = with_rule_tests(files, rules)

    quick, files = _run_picked(files, command, state, trusted, at_merge, counts)
    if part := len(set(files_of_tests(files)) - set(files)):
        left_out += f"; {part} test file(s) ran only in part"
    which = f"{which}: {', '.join(files)}{f'{not_there}; {earlier}' if earlier else left_out}"
    if not quick["ok"]:
        return _judge_failed(quick, which, command, at_merge)
    if trusted:
        quick["summary"] = (f"{quick['summary']} ({which}; the whole suite wasn't run by the check, going by the "
                            f"change's size or TEST_SCOPE: `{command}` runs it)")
        return {**quick, "command": command}
    if not at_merge:
        passed_related[(workspace(), state)] = (files, quick.get("test_count"), quick.get("counts"))
        return None
    result = _left_to_merge(command, f"{quick['summary']} ({which})", quick, tests_fact("related", quick))
    if earlier or tree:
        base["first_look"] = look if earlier else {
            "tree": tree, "result": result, "said": f"{quick['summary'].strip('= ')}, in {len(files_of_tests(files))} test file(s)"}
    return result


def _left_to_merge(command: str, summary: str, result: dict | None = None, tests: dict[str, Any] | None = None) -> dict:
    """What the check says of a change it doesn't settle, because the merge runs the whole suite on it."""
    return {"ok": True, "failing": [], "output": "", **(result or {}), "command": command, "due": True,
            "tests": tests or tests_fact("none"), "summary": f"{summary}; the whole suite is left to the merge"}


def _run_picked(files: list[str], command: str, state: str, trusted: bool, at_merge: bool,
                counts: dict[str, int]) -> tuple[dict, list[str]]:
    """Run these test files and tests: the result, and what of them ran in the end."""
    def run(files: list[str]) -> dict:
        targeted = f"{command} {' '.join(shlex.quote(f) for f in files)}"
        parallel = False
        if at_merge:
            # Verbose, so that a run stopped at its limit has named the tests that finished
            targeted += PYTEST_VERBOSE
            parallel = many_tests(files, counts) and bool(parallel_option(command))
        # A copy: the summary is added to later
        return {**cached_targeted_run(targeted, state, drop_flaky=True, limit=RELATED_TIMEOUT if at_merge else None,
                                       parallel=parallel, settles=trusted)}
    quick = run(files)
    if (missing := quick.get("not_found")) and files_of_tests(files) != files:
        # The project has its own rules for what is a test, and pytest runs nothing when one of the names isn't
        whole = files_of_tests([name for name in files if any(path.endswith(name) for path in missing)]) or files_of_tests(files)
        files = list(dict.fromkeys(file if (file := name.split("::")[0]) in whole else name for name in files))
        quick = run(files)
    return quick, files


def _judge_failed(quick: dict, which: str, command: str, at_merge: bool) -> dict | None:
    """
    What a run of these tests that didn't pass means for the change: it goes back to the lead for a failure that's new,
    and what they can't tell is left to the whole suite (None: it runs here).
    """
    if quick["failing"]:
        before = results_before(quick["failing"], related=True)
        left = set(quick["failing"]) - set(before.get("failing", [])) - known_failures()
        if not left:
            # They failed before the change too: the whole suite decides
            return _left_to_merge(command, f"{quick['summary']} ({which})", quick,
                                  tests_fact("related", quick, passed=True)) if at_merge else None
        undecided = not_compared(left, before)
        if at_merge and len(undecided) == len(left):
            # The merge compares them with the origin branch
            return _left_to_merge(command, f"{quick['summary']} ({which}); {why_not_compared(undecided)}",
                                  tests=tests_fact("related", quick))
    elif at_merge:
        # No test failed by name: they ran out of time, or pytest couldn't start or was ended. The merge's run tells
        # whether that's the change's doing, by comparing with the origin branch
        return _left_to_merge(command, f"{which} didn't run to the end ({quick['summary']})",
                              {"ending": quick.get("ending", "")}, tests_fact("related", quick))
    return {**quick, "summary": f"{quick['summary']} ({which})", "command": command}
