# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Which tests the check runs before the merge: a first look with the changed tests, the nearest others, the rule tests and those
of recorded files, and after a revision only what changed since.
"""
import json
import re
from pathlib import Path

import pytest

from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from tests.support.coding_flow import (
    APPROVED,
    BIG,
    FAILING_TEST,
    FIVE_PASSED,
    GUARD,
    LARGE,
    LARGE_FILES,
    SWAPPED,
    change,
    full_runs,
    noted_test_runs,
    proof_of,
    the_check_ran_it_all,
    write_in_worktree,
)
from tests.support.fakes import tool_call
from tests.support.git_repos import commit_on_origin, content_on_origin, git
from tests.support.tool_parts import git_and_checks

# update_branch isn't sent with every request: the lead loads it first
UPDATE = [tool_call("load_tools", names=["update_branch"]), tool_call("update_branch")]


def _was_updated(agents) -> bool:
    return any(r.name == "update_branch" and not r.is_error and "No conflicts" in str(r.content)
               for call in agents["code"].llm.messages for message in call for r in message.tool_results)


def test_a_first_look_runs_the_changed_tests_and_the_nearest_others_up_to_its_share(gated, healthy, monkeypatch):
    # pkg/m0.py is imported by test_near_*, and by test_a_far through pkg/uses.py
    near = "from pkg.m0 import f1\n\n\ndef test_one():\n    assert f1() == 1\n\n\ndef test_two():\n    pass\n"
    commit_on_origin(healthy, "pkg/m0.py", "def f1():\n    return 1\n", "Add m0")
    commit_on_origin(healthy, "pkg/uses.py", "from pkg.m0 import f1\n", "Use m0")
    commit_on_origin(healthy, "tests/test_a_far.py", near.replace("pkg.m0", "pkg.uses"), "Add a far test")
    commit_on_origin(healthy, "tests/test_near_1.py", near, "Add a near test")
    commit_on_origin(healthy, "tests/test_near_2.py", near, "Add another near test")
    monkeypatch.setattr(git_and_checks, "FIRST_LOOK_TESTS", 6)
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    result = change(script, LARGE).run("@task add modules", session_id="s")
    # Its own four tests, and one of the near files: two test functions fit in what is left of six
    assert re.findall(r"tests/(\w+)\.py", runs[0][1]) == ["test_m0", "test_m1", "test_m2", "test_m3", "test_near_1"]
    assert "2 more test file(s) the change can affect weren't run" in result.output
    assert full_runs(runs) == ["merge"] and content_on_origin(healthy, "pkg/m0.py") == BIG, runs


RULE = "from pathlib import Path\n\n\ndef test_rule():\n    assert not Path('pkg/banned.py').exists()\n\n\ndef test_other():\n    pass\n"


def _rules(*names: str) -> None:
    """RULE_TESTS in the home project's settings, which the `gated` fixture works from."""
    file = Path("modulus.toml")
    file.write_text(file.read_text().replace("# RULE_TESTS = []", f"RULE_TESTS = {json.dumps(names)}"))


def test_a_change_that_breaks_a_rule_no_picked_test_checks_goes_back_before_the_merge(gated, healthy, monkeypatch):
    commit_on_origin(healthy, "tests/test_rules.py", RULE, "Add a rule")
    _rules("tests/test_rules.py")
    script, agents = gated
    runs = noted_test_runs(monkeypatch)
    change(script, {**LARGE, "pkg/banned.py": "x = 1\n"}, rounds=2).run("@task add modules", session_id="s")
    assert "tests/test_rules.py::test_rule" in str(agents["code"].llm.messages[1][-1].content)
    assert full_runs(runs) == [] and content_on_origin(healthy, "pkg/m0.py") is None, runs


def test_rule_tests_run_once_in_each_check_and_a_missing_one_is_named(gated, healthy, monkeypatch):
    """Also in the check of a revision without a test file, and when the change has one of them itself."""
    commit_on_origin(healthy, "tests/test_rules.py", RULE, "Add a rule")
    _rules("tests/test_rules.py", "tests/test_m0.py", "tests/test_gone.py")
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    checks, _said, result = _revised(script, _writes(SMALL_REVISION))
    assert _looked_at(runs) == [[*ALL_FOUR, "test_rules"], ["test_rules", "test_m0"]], runs
    assert all("named in RULE_TESTS but not there: tests/test_gone.py" in check["summary"] for check in checks), checks
    assert full_runs(runs) == ["merge"] and content_on_origin(healthy, "pkg/m0.py") == SMALL_REVISION["pkg/m0.py"], result.output


@pytest.mark.parametrize("files, rule, ran", [
    ({"pkg/alone.py": "x = 1\n"}, "tests/test_rules.py", [["test_rules"]]),    # no test of its own: the rules settle nothing
    ({"NOTES.md": "notes\n"}, "tests/test_rules.py", []),
    ({"pkg/alone.py": "x = 1\n"}, "tests/test_elsewhere.py", []),              # another repository's setting
])
def test_rule_tests_alone_do_not_settle_a_change(gated, healthy, monkeypatch, files, rule, ran):
    commit_on_origin(healthy, "tests/test_rules.py", RULE, "Add a rule")
    _rules(rule)
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    result = change(script, files).run("@task add it", session_id="s")
    [name] = files
    assert _looked_at(runs) == ran and content_on_origin(healthy, name) == files[name], result.output
    assert full_runs(runs) == ([] if name == "NOTES.md" else ["merge"]) and "not there" not in result.output


def test_a_rule_test_picked_only_in_part_runs_whole_and_once():
    picked = ["tests/test_a.py::test_x", "tests/test_b.py::test_y", "tests/test_c.py"]
    assert git_and_checks._with_rules(picked, ["tests/test_a.py", "tests/test_c.py"]) == [
        "tests/test_b.py::test_y", "tests/test_c.py", "tests/test_a.py"]


def _recorded(healthy, reader: str) -> None:
    """A tool's description in a settings file, recorded in a golden file that `reader` compares with."""
    commit_on_origin(healthy, "agents/lead.toml", 'description = "Hand a change to a cheaper agent"\n', "Add an agent")
    commit_on_origin(healthy, "tests/golden/surface.json", '["Hand a change to a cheaper agent"]\n', "Record it")
    commit_on_origin(healthy, "tests/test_z_surface.py", reader, "Compare with the record")


SURFACE = '''import json
from pathlib import Path


def said():
    return Path("agents/lead.toml").read_text().split('"')[1]


def test_slow():
    pass


def test_surface():
    assert json.loads(Path("tests/golden/surface.json").read_text()) == [said()]
'''
NEW_HELP = {**LARGE, "agents/lead.toml": 'description = "Give a change to a cheaper agent"\n'}


def test_a_changed_description_that_a_golden_file_has_goes_back_before_the_merge(gated, healthy, monkeypatch):
    """The share is full with the change's own tests: the one that names the recorded file runs all the same, first."""
    _recorded(healthy, SURFACE)
    monkeypatch.setattr(git_and_checks, "FIRST_LOOK_TESTS", 4)
    script, agents = gated
    runs = noted_test_runs(monkeypatch)
    change(script, NEW_HELP, rounds=2).run("@task reword it", session_id="s")
    assert " tests/test_z_surface.py::test_surface tests/test_m0.py" in runs[0][1], runs
    assert not any("tests/test_z_surface.py " in command for _, command in runs)
    told = str(agents["code"].llm.messages[1][-1].content)
    assert "tests/test_z_surface.py::test_surface" in told and full_runs(runs) == []
    assert content_on_origin(healthy, "pkg/m0.py") is None


def test_the_tests_of_recorded_files_count_in_the_first_looks_share_and_have_a_cap(monkeypatch):
    monkeypatch.setattr(git_and_checks, "FIRST_LOOK_TESTS", 10)
    monkeypatch.setattr(git_and_checks, "RECORDED_TESTS", 4)
    counts = {"tests/test_near.py": 4, "tests/test_far.py": 4, "tests/test_big.py": 5, "tests/test_a.py": 9, "tests/test_b.py": 2}
    recorded = {"tests/test_a.py": ["tests/test_a.py::test_x", "tests/test_a.py::test_y"], "tests/test_big.py": [],
                "tests/test_b.py": []}
    near = ["tests/test_near.py", "tests/test_far.py"]
    look = git_and_checks._first_look([*near, *recorded], ["pkg/x.py"], counts, recorded)
    # Four of the ten are for the recorded files. test_big has more than that, so it waits for its turn
    assert look == [*recorded["tests/test_a.py"], "tests/test_b.py", "tests/test_near.py"]
    assert git_and_checks._first_look(near, ["pkg/x.py"], counts) == near
    # Of more functions than the cap, the first ones
    many = [f"tests/test_a.py::test_{n}" for n in range(9)]
    assert git_and_checks._first_look(near, ["pkg/x.py"], counts, {"tests/test_a.py": many}) == [*many[:4], "tests/test_near.py"]
    # With room left the whole file runs, and still first
    monkeypatch.setattr(git_and_checks, "FIRST_LOOK_TESTS", 30)
    one = {"tests/test_a.py": many[:1]}
    assert git_and_checks._first_look([*one, *near], ["pkg/x.py"], counts, one) == ["tests/test_a.py", *near]
    # One of the change's own test files runs whole, once
    monkeypatch.setattr(git_and_checks, "FIRST_LOOK_TESTS", 10)
    changed = git_and_checks._first_look([*near, *recorded], ["tests/test_a.py"], counts, recorded)
    assert changed == ["tests/test_b.py", "tests/test_a.py"]


def test_a_test_pytest_does_not_find_by_name_has_its_whole_file_run(gated, healthy, monkeypatch):
    """A project's own rules for what is a test: pytest ends without running anything when it finds one name of a few not."""
    _recorded(healthy, SURFACE + "\n\ntest_surface.__test__ = False\n")
    # Another one that is found stays the one test it is
    commit_on_origin(healthy, "tests/test_y.py", "def test_y():\n    'surface.json'\n\n\ndef test_no():\n    pass\n", "Add y")
    monkeypatch.setattr(git_and_checks, "FIRST_LOOK_TESTS", 4)
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    result = change(script, NEW_HELP).run("@task reword it", session_id="s")
    assert "tests/test_z_surface.py::test_surface" in runs[0][1], runs
    assert "tests/test_y.py::test_y tests/test_z_surface.py tests/test_m0.py" in runs[1][1], runs
    assert "6 passed" in result.output and "; 1 test file(s) ran only in part" in result.output, result.output
    assert full_runs(runs) == ["merge"] and content_on_origin(healthy, "agents/lead.toml") == NEW_HELP["agents/lead.toml"]


REVISE = ('{"verdict": "revise", "problems": [{"where": "pkg/m0.py:2", "problem": "Change it", "fix": "Change it"}], '
          '"checked": "the diff"}')


def _revised(script, *revisions, files=LARGE, request="@task add modules", on_event=None):
    """
    Run a change the reviewer sends back once for each of `revisions`, functions that make them in the worktree. The
    checks of the run, and what `tests` said after each check that the reviewer read.
    """
    from modulus.core import settings

    settings.set_var("REVIEW_ROUNDS", str(len(revisions) + 1))
    said = []

    def review(verdict):
        def read():
            said.append(git_and_checks._baseline[Path(WORKSPACE_OVERRIDE.get() or "")]["tests_run"])
            return verdict
        return read
    flow = change(script, files, code=[lambda: write_in_worktree(files) or "Made the change", *revisions,
                                        *["I can't fix that"] * 4],
                   code_review=[*[review(REVISE)] * len(revisions), review(APPROVED)])
    flow.config.max_rounds = max(flow.config.max_rounds, len(revisions) + 1)
    result = flow.run(request, session_id="s", on_event=on_event)
    return [json.loads(s["output"]) for s in result.trace if s["step"] == "check"], said, result


def _writes(files):
    return lambda: write_in_worktree(files) or "Revised it"


def _looked_at(runs) -> list[list[str]]:
    """The test files of each run at the check that wasn't of the whole suite."""
    return [re.findall(r"tests/(\w+)\.py", command) for label, command in runs if not label and " tests/" in command]


ALL_FOUR = ["test_m0", "test_m1", "test_m2", "test_m3"]
SMALL_REVISION = {"pkg/m0.py": BIG + "x = 1\n"}
FOUR_PASSED = {"scope": "related", "status": "passed", "passed": 4, "failed": 0, "skipped": 0}


def test_after_each_revision_the_check_runs_only_the_test_files_changed_since_the_first_look(gated, healthy, monkeypatch):
    """Four revisions of one change: no file, no test file, test files, and then no test file again."""
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    new = "def test_new():\n    pass\n"

    def commit_only():
        git(WORKSPACE_OVERRIDE.get(), "add", "-A")
        git(WORKSPACE_OVERRIDE.get(), "commit", "-qm", "The same files")
        return "It's right as it is"

    def change_tests():
        write_in_worktree({"tests/test_m1.py": LARGE["tests/test_m1.py"] + "\n\n" + new,
                            "tests/test_new.py": new, "tests/sample.txt": "x\n", "tests/helpers.py": "x = 1\n"})
        (Path(WORKSPACE_OVERRIDE.get() or "") / "tests" / "test_m3.py").unlink()
        return "Revised it"
    last = {"pkg/m0.py": BIG + "x = 2\n"}
    checks, said, result = _revised(script, commit_only, _writes(SMALL_REVISION), change_tests, _writes(last))
    three_passed = {**FOUR_PASSED, "passed": 3}
    assert said == [FOUR_PASSED, FOUR_PASSED, {"scope": "none"}, three_passed, three_passed]
    assert _looked_at(runs) == [ALL_FOUR, ["test_m1", "test_new"], ["test_m1", "test_new"]], runs
    assert full_runs(runs) == ["merge"], runs
    assert content_on_origin(healthy, "pkg/m0.py") == last["pkg/m0.py"], result.output
    same, none, some, last_summary = (check["summary"] for check in checks[1:])
    assert same == checks[0]["summary"]
    # The first look's pass is told as one of the files from before the revision, and its counts aren't the final files'
    assert none.startswith("no tests run on the revised files") and "before the revision" in none
    assert "4 passed" in none.split("before the revision", 1)[1] and "left to the merge" in none
    now, earlier = some.split("before the revision, the first look passed: ", 1)
    assert "3 passed" in now and "4 passed" not in now and earlier.startswith("4 passed")
    assert last_summary in result.output


def test_a_revision_whose_own_test_fails_goes_back_and_the_next_look_is_a_whole_one(gated, healthy, monkeypatch):
    script, agents = gated
    runs = noted_test_runs(monkeypatch)
    _revised(script, _writes({"tests/test_x.py": FAILING_TEST}),
             _writes({"tests/test_x.py": "def test_broken():\n    pass\n"}))
    assert "tests/test_x.py::test_broken" in str(agents["code"].llm.messages[2][-1].content)
    looks = [files for files in _looked_at(runs) if files != ["test_x"]]
    assert looks[0] == ALL_FOUR and sorted(looks[-1]) == [*ALL_FOUR, "test_x"] and len(looks) == 2, runs


@pytest.mark.parametrize("first", ["failed", "stopped"])
def test_after_a_first_look_that_did_not_pass_the_next_one_is_a_first_look_too(gated, healthy, monkeypatch, first):
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    if first == "failed":
        change(script, {**LARGE, "tests/test_m0.py": FAILING_TEST},
                code=[_writes({**LARGE, "tests/test_m0.py": FAILING_TEST}), _writes(LARGE)]
                ).run("@task add modules", session_id="s")
    else:
        monkeypatch.setattr(git_and_checks, "RELATED_TIMEOUT", 0.01)      # pytest can't even start in that

        def revise():
            monkeypatch.setattr(git_and_checks, "RELATED_TIMEOUT", 120)
            return _writes(SMALL_REVISION)()
        _revised(script, revise)
    looks = [files for files in _looked_at(runs) if files != ["test_m0"]]
    assert looks == [ALL_FOUR, ALL_FOUR], runs


def test_after_the_merges_whole_run_failed_the_check_takes_a_first_look_again_and_the_event_has_the_last_run(
        gated, healthy, monkeypatch):
    script, _ = gated
    commit_on_origin(healthy, "tests/test_guard.py", GUARD, "Add a guard test")
    runs = noted_test_runs(monkeypatch)
    _result, tests, files = proof_of(change(script, LARGE, rounds=2, code=[
        _writes(LARGE), _writes({"pkg/m1.py": BIG + "x = 1\n"}), *["I can't fix that"] * 4]))
    # What the merge step committed comes after what's uncommitted, so the order may differ
    assert [sorted(files) for files in _looked_at(runs)[:2]] == [ALL_FOUR, ALL_FOUR], runs
    assert content_on_origin(healthy, "pkg/m0.py") is None
    assert tests == {**FIVE_PASSED, "status": "failed", "failed": 1} and files == LARGE_FILES


def test_after_a_whole_run_by_the_lead_failed_the_check_takes_a_first_look_again(gated, healthy, monkeypatch):
    script, _ = gated
    commit_on_origin(healthy, "tests/test_guard.py", GUARD, "Add a guard test")
    runs = noted_test_runs(monkeypatch)

    def revise_and_run_everything():
        write_in_worktree(SMALL_REVISION)
        git_and_checks._test_run()        # what the lead's run_tests runs; the check goes by its result
        return "Revised it"
    _revised(script, revise_and_run_everything, _writes({"pkg/m1.py": BIG + "x = 1\n"}))
    # Besides the failing test on its own, once more
    looks = [sorted(files) for files in _looked_at(runs) if files != ["test_guard"]]
    assert looks[:2] == [ALL_FOUR, ALL_FOUR], runs


@pytest.mark.parametrize("scope, looks, before, full", [
    ("auto", [ALL_FOUR, ALL_FOUR], [], ["merge"]),
    # The second run is on the updated files, which are the ones that land
    ("full", [], ["check"], ["check", "check"]),
])
def test_a_run_from_before_update_branch_does_not_count_for_the_updated_files(gated, healthy, monkeypatch, scope, looks,
                                                                              before, full):
    from modulus.core import settings

    settings.set_var("TEST_SCOPE", scope)
    script, agents = gated
    runs, before_update = noted_test_runs(monkeypatch), []

    def revise_while_origin_moves():
        before_update.extend(full_runs(runs))
        commit_on_origin(healthy, "pkg/other.py", "def o():\n    return 1\n", "Add other")
        return REVISE
    result = change(script, LARGE, code=[lambda: write_in_worktree(LARGE) or "Made it", *UPDATE, "Brought it up to date"],
                     code_review=[revise_while_origin_moves, APPROVED]).run("@task add modules", session_id="s")
    assert _was_updated(agents) and before_update == before
    assert _looked_at(runs) == looks, runs
    assert content_on_origin(healthy, "pkg/m0.py") == BIG, result.output
    assert content_on_origin(healthy, "pkg/other.py") is not None
    assert full_runs(runs) == full, runs


@pytest.mark.parametrize("case", ["not to commit", "related", "small"])
def test_a_revision_gets_all_its_tests_where_no_full_run_follows(gated, healthy, monkeypatch, case):
    from modulus.core import settings

    script, _ = gated
    events = []
    runs, files, request = noted_test_runs(monkeypatch), LARGE, "@task add modules"
    revision: dict[str, str] = SMALL_REVISION
    if case == "not to commit":
        request += ", don't commit"
    else:
        settings.set_var("REVIEW_LINES", "1")
        if case == "related":
            settings.set_var("TEST_SCOPE", "related")
        else:
            files, revision = SWAPPED, {"pkg/calc.py": "def add(a, b):\n    return a + b + 0\n"}
    *_, result = _revised(script, _writes(revision), files=files, request=request, on_event=events.append)
    assert _looked_at(runs) == [["test_calc"] if case == "small" else ALL_FOUR] * 2, runs
    assert full_runs(runs) == (["check", "check"] if case == "not to commit" else []), runs
    if case == "not to commit":
        assert content_on_origin(healthy, "pkg/m0.py") is None
        the_check_ran_it_all(result)
        [event] = [e for e in events if e["event"] == "merge"]
        assert event["tests"]["status"] == "passed" and event["files"] == LARGE_FILES
