# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The whole test suite runs once per change: at the merge, or at the check where no merge follows."""
from pathlib import Path

import pytest

from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking
from tests.support.coding_flow import (
    APPROVED,
    BIG,
    FIVE_PASSED,
    GUARD,
    LARGE,
    LARGE_FILES,
    SWAPPED,
    change,
    facts_in,
    full_runs,
    merge_approval,
    noted_test_runs,
    proof_of,
    the_check_ran_it_all,
    write_in_worktree,
)
from tests.support.git_repos import commit_on_origin, content_on_origin, flow_branches, git
from tests.support.tool_parts import git_and_checks


@pytest.mark.parametrize("moved", [False, True])
def test_a_large_change_runs_its_own_tests_at_the_check_and_the_whole_suite_once_at_the_merge(gated, healthy,
                                                                                              monkeypatch, moved):
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    then = (lambda: commit_on_origin(healthy, "NOTES.md", "notes\n", "Add notes")) if moved else None
    result, tests, files = proof_of(change(script, LARGE, then))
    assert content_on_origin(healthy, "pkg/m0.py") == BIG, result.output
    assert full_runs(runs) == ["merge"], runs
    assert (tests, files) == (FIVE_PASSED, LARGE_FILES)
    related = runs[0][1]
    assert all(f"tests/test_m{n}.py" in related for n in range(4)) and "test_calc" not in related
    # The answer says both, and which was which
    checked, merged = (result.output.split(mark, 1)[1].splitlines()[0] for mark in ("Checked: ", "Checked at the merge"))
    assert "4 passed" in checked and "tests/test_m0.py" in checked and "5 passed" in merged


def test_a_failure_only_the_whole_suite_finds_goes_back_to_the_lead_from_the_merge(gated, healthy, monkeypatch):
    script, agents = gated
    commit_on_origin(healthy, "tests/test_guard.py", GUARD, "Add a guard test")
    before = git(healthy, "rev-parse", "HEAD")
    runs, at_second_round = noted_test_runs(monkeypatch), []

    def fix():
        at_second_round.append(git(healthy, "rev-parse", "HEAD"))
        (Path(WORKSPACE_OVERRIDE.get()) / "pkg" / "m0.py").unlink()
        (Path(WORKSPACE_OVERRIDE.get()) / "tests" / "test_m0.py").unlink()
        return "Left m0 out"
    flow = change(script, LARGE, code=[lambda: write_in_worktree(LARGE), fix])
    result = flow.run("@task add modules", session_id="s")
    told = str(agents["code"].llm.messages[1][-1].content)
    assert "tests/test_guard.py::test_no_m0" in told and "moved since" not in told
    assert at_second_round == [before], "the change landed before the whole suite passed"
    assert content_on_origin(healthy, "pkg/m1.py") == BIG and content_on_origin(healthy, "pkg/m0.py") is None, result.output
    assert full_runs(runs) == ["merge", "merge"], runs        # the one that failed, and the one that landed


@pytest.mark.parametrize("moved", [False, True])
def test_test_scope_full_runs_the_whole_suite_at_the_check(gated, healthy, monkeypatch, moved):
    from modulus.core import settings

    settings.set_var("TEST_SCOPE", "full")
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    then = (lambda: commit_on_origin(healthy, "NOTES.md", "notes\n", "Add notes")) if moved else None
    result, tests, files = proof_of(change(script, LARGE, then))
    assert content_on_origin(healthy, "pkg/m0.py") == BIG, result.output
    assert (tests, files) == (FIVE_PASSED, LARGE_FILES)
    # That run was on the very files that land, unless the origin branch moved
    assert full_runs(runs) == (["check", "merge"] if moved else ["check"]), runs


def test_a_large_change_already_on_the_origin_branch_ends_as_merged_without_a_full_run(gated, healthy, monkeypatch):
    script, _ = gated
    runs, landed = noted_test_runs(monkeypatch), []

    def land_it_another_way():
        for name, content in LARGE.items():
            (healthy / name).write_text(content)
        git(healthy, "add", "-A")
        git(healthy, "commit", "-qm", "Add the modules another way")
        landed.append(git(healthy, "rev-parse", "HEAD").strip())
    result = change(script, LARGE, land_it_another_way).run("@task add modules", session_id="s")
    assert "Everything on" in result.output and "not merged" not in result.output.lower(), result.output
    assert git(healthy, "rev-parse", "HEAD").strip() == landed[0]
    assert full_runs(runs) == [], runs


def test_a_full_run_at_the_check_does_not_count_for_a_commit_without_some_of_its_files(gated, healthy, monkeypatch):
    from modulus.core import settings

    settings.set_var("TEST_SCOPE", "full")
    script, agents = gated
    runs = noted_test_runs(monkeypatch)
    # The test passes only with .token there, which is left out of the commit
    files = {**LARGE, ".token": "abc\n", "tests/test_token.py": "from pathlib import Path\n\n\ndef test_token():\n"
             "    assert (Path(__file__).parent.parent / '.token').exists()\n"}
    change(script, files, rounds=2).run("@task add modules", session_id="s")
    assert full_runs(runs)[:2] == ["check", "merge"], runs
    assert content_on_origin(healthy, "tests/test_token.py") is None
    assert "tests/test_token.py::test_token" in str(agents["code"].llm.messages[1][-1].content)


def test_with_no_one_to_approve_the_merge_the_check_runs_the_whole_suite_and_the_branch_stays(gated, healthy, monkeypatch):
    script, _ = gated
    merge_approval(monkeypatch, "ask")
    runs, events = noted_test_runs(monkeypatch), []
    result = change(script, LARGE).run("@task add modules", session_id="s", on_event=events.append)
    assert content_on_origin(healthy, "pkg/m0.py") is None and "not merged" in result.output
    assert full_runs(runs) == ["check"], runs
    the_check_ran_it_all(result)
    facts = facts_in(events)
    assert facts["merged"] is False and "for the person to merge" in facts["why_not_merged"]
    assert [facts["branch"]] == flow_branches(healthy)


def test_where_no_merge_follows_the_check_finds_what_only_the_whole_suite_does(gated, healthy, monkeypatch):
    script, agents = gated
    commit_on_origin(healthy, "tests/test_guard.py", GUARD, "Add a guard test")
    change(script, LARGE, rounds=2).run("@task add modules, don't commit", session_id="s")
    assert not (healthy / "pkg" / "m0.py").exists()
    assert "tests/test_guard.py::test_no_m0" in str(agents["code"].llm.messages[1][-1].content)


def test_merge_approval_turned_on_after_the_check_runs_the_whole_suite_before_asking(gated, healthy, monkeypatch):
    from modulus.core import settings

    script, _ = gated
    runs, runs_when_asked = noted_test_runs(monkeypatch), []

    def review():
        settings.set_var("MERGE_APPROVAL", "ask")       # /merge ask, while the reviewer reads
        return APPROVED

    def person(question, choices):
        runs_when_asked.append(full_runs(runs))
        return "keep it on its branch"
    with asking(person):
        result = change(script, LARGE, code_review=[review]).run("@task add modules", session_id="s")
    assert runs_when_asked == [["check"]], result.output
    assert content_on_origin(healthy, "pkg/m0.py") is None
    [kept] = flow_branches(healthy)
    assert kept in result.output and "git merge" in result.output


@pytest.mark.parametrize("files", [
    {"pkg/alone.py": "def g():\n    return 1\n"},                                        # small, and no test at all
    {"pkg/alone.py": "x = 1\n", "pkg/m1.py": BIG[:20], "tests/test_m1.py": "import pkg.m1\n\n\ndef test_m1():\n    pass\n"},
])
def test_a_change_its_tests_do_not_cover_gets_the_whole_suite_at_the_merge(gated, healthy, monkeypatch, files):
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    result = change(script, files).run("@task add alone", session_id="s")
    assert content_on_origin(healthy, "pkg/alone.py") == files["pkg/alone.py"], result.output
    assert full_runs(runs) == ["merge"] and "left to the merge" in result.output, runs
    if len(files) == 1:
        assert len(runs) == 1 and "no tests found for the changed files" in result.output


@pytest.mark.parametrize("moved", [False, True])
def test_a_small_change_its_tests_cover_lands_on_them_unless_the_origin_branch_moved(gated, healthy, monkeypatch, moved):
    commit_on_origin(healthy, "tests/test_uses.py", "from pkg.calc import add\n\n\ndef test_uses():\n    assert add(1, 1)\n",
                      "Add another test")
    monkeypatch.setattr(git_and_checks, "FIRST_LOOK_TESTS", 1)        # all its tests run, whatever a first look's share is
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    then = (lambda: commit_on_origin(healthy, "NOTES.md", "notes\n", "Add notes")) if moved else None
    result, tests, files = proof_of(change(script, SWAPPED, then), "@task swap them")
    assert content_on_origin(healthy, "pkg/calc.py") == SWAPPED["pkg/calc.py"], result.output
    assert "tests/test_calc.py tests/test_uses.py" in runs[0][1] and full_runs(runs) == (["merge"] if moved else []), runs
    assert "2 passed" in result.output and "weren't run" not in result.output
    assert tests == {"scope": "full" if moved else "related", "status": "passed", "passed": 2, "failed": 0, "skipped": 0}
    assert files == {"count": 1, "paths": ["pkg/calc.py"]}
    assert "the whole suite wasn't run by the check" in result.output
    assert ("Checked at the merge" in result.output) is moved


@pytest.mark.parametrize("broken_before", [False, True])
def test_a_test_command_without_test_names_runs_once_at_the_merge(gated, healthy, monkeypatch, broken_before):
    script, agents = gated
    # Passes while pkg/m0.py isn't there, or never: then it isn't the change's doing
    monkeypatch.setenv("CODE_TEST_COMMAND", "false" if broken_before else "test ! -e pkg/m0.py")
    runs = noted_test_runs(monkeypatch)
    change(script, LARGE, rounds=2).run("@task add modules", session_id="s")
    assert runs[0][0] == " (on the merged result)"
    assert (content_on_origin(healthy, "pkg/m0.py") == BIG) is broken_before
    if not broken_before:
        assert "fail on the merged tree" in str(agents["code"].llm.messages[1][-1].content)


def test_when_every_failure_counts_an_old_one_still_stops_the_merge(gated, repo):
    from modulus.core import settings

    settings.set_var("TEST_BASELINE", "false")          # tests/test_calc.py fails already
    script, _ = gated
    change(script, {"pkg/alone.py": "x = 1\n"}, rounds=2).run("@task add alone", session_id="s")
    assert content_on_origin(repo, "pkg/alone.py") is None


@pytest.mark.parametrize("breaks", [False, True])
def test_a_change_applied_to_the_working_tree_gets_the_whole_suite_with_the_persons_files(gated, healthy, monkeypatch,
                                                                                         breaks):
    script, agents = gated
    if breaks:
        commit_on_origin(healthy, "tests/test_guard.py", GUARD, "Add a guard test")
    (healthy / "pkg" / "mine.py").write_text("x = 1\n")            # the person's, uncommitted
    runs = noted_test_runs(monkeypatch)
    result = change(script, {**LARGE, "pkg/mine.py": "x = 2\n"}, rounds=2).run("@task add modules", session_id="s")
    assert full_runs(runs)[0] == "merge", runs
    if breaks:
        assert (healthy / "pkg" / "mine.py").read_text() == "x = 1\n" and not (healthy / "pkg" / "m0.py").exists()
        assert "tests/test_guard.py::test_no_m0" in str(agents["code"].llm.messages[1][-1].content)
    else:
        assert (healthy / "pkg" / "mine.py").read_text() == "x = 2\n", result.output
        assert full_runs(runs) == ["merge"] and "Checked at the merge" in result.output, runs
        assert flow_branches(healthy) == []
