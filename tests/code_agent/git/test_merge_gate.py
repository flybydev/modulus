# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The code flow merges a change into the origin branch only after it passed the checks and (when it needs one) the review, in
its own step, never from inside an agent. Whatever lands on the origin branch was checked in exactly that tree, and on the
merged result when the origin branch moved. The person's uncommitted files come along and stay uncommitted.

The flow runs with worktree isolation against a real git repository, with scripted models, here and in the files beside this
one for the commit step and work that stopped or waits. checks/test_choosing_tests.py has when the whole suite runs.
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core import settings
from modulus.core.git.branches import CheckUnfinished
from modulus.core.git.worktree import _snapshot_working_tree
from modulus.core.insights import Report, load_runs
from modulus.core.project import load_project
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking
from modulus.core.runs import RunStore
from tests.support.coding_flow import (
    APPROVED,
    BIG,
    FAILING_TEST,
    change,
    facts_in,
    merge_approval,
    noted_test_runs,
    proof_of,
)
from tests.support.fakes import tool_call
from tests.support.git_repos import commit_all, commit_on_origin, content_on_origin, flow_branches, git
from tests.support.tool_parts import code, git_and_checks


def test_no_agent_in_the_home_project_has_the_merge_tool(home_template):
    project = load_project(home_template)
    holders = [name for name, cfg in project.agents.items()
               if "merge_to_origin" in cfg["agent"].tools]
    assert holders == [], f"agents that can still merge by themselves: {holders}"


def test_nothing_tells_an_agent_to_merge_by_itself():
    home = Path(HOME_TEMPLATE)
    texts = [p for p in (home / "prompts").rglob("*") if p.is_file()]
    texts += [home / "functions" / "code_tools" / "session_tools.py"]
    offenders = [str(p.relative_to(home)) for p in texts if "call merge_to_origin" in p.read_text(encoding="utf-8")]
    assert offenders == []


def test_an_approved_change_lands_on_the_origin_branch_with_its_message_and_says_so(gated, repo):
    script, agents = gated
    flow = script(code=[tool_call("write_file", path="pkg/more.py", content=BIG), tool_call("read_file", path="pkg/calc.py"),
                        tool_call("edit_file", path="pkg/calc.py", old="a - b", new="a + b"), "Added pkg/more.py"],
                  code_review=[APPROVED], code_commit=["Add twenty numbered helper functions\n\nEach f<n> returns n."])
    events = []
    out = flow.run("@task add twenty functions, numbered, each returning its number", session_id="s",
                   on_event=events.append).output
    assert out.startswith("Added pkg/more.py")
    assert content_on_origin(repo, "pkg/more.py") == BIG
    # The origin checkout's files follow its branch, and no flow branch is left behind
    assert git(repo, "status", "--porcelain") == ""
    assert flow_branches(repo) == []
    # The answer ends with what was checked and changed, and the event says where it landed
    assert "Checked:" in out and "passed" in out.split("Checked:", 1)[1].splitlines()[0]
    assert "pkg/calc.py (+1 -1)" in out.split("Changed:", 1)[1].splitlines()[0]
    facts = facts_in(events)
    assert facts["merged"] is True and "why_not_merged" not in facts
    assert facts["commit"] == git(repo, "rev-parse", "HEAD")
    assert facts["branch"] == git(repo, "branch", "--show-current")
    assert git(repo, "log", "-1", "--format=%s") == "Add twenty numbered helper functions"
    assert "Each f<n> returns n." in git(repo, "log", "-1", "--format=%b")
    # The commit agent saw the change it describes
    assert "pkg/more.py" in str(agents["code_commit"].llm.messages[0])
    subjects = git(repo, "log", "--format=%s", "-5").splitlines()
    assert not any("uncommitted work from run" in s for s in subjects), subjects


def test_a_change_whose_tests_keep_failing_never_reaches_the_origin_branch(gated, repo):
    script, _ = gated
    before = git(repo, "rev-parse", "HEAD")
    flow = script(code=[tool_call("write_file", path="tests/test_x.py", content=FAILING_TEST), "Added a test",
                        "Tried again", "Tried once more", "Still failing"])
    result = flow.run("@task add a test", session_id="s")
    assert git(repo, "rev-parse", "HEAD") == before
    # The work is kept on a branch the report names, not thrown away
    branches = flow_branches(repo)
    assert len(branches) == 1 and branches[0] in result.output
    assert git(repo, "show", f"{branches[0]}:tests/test_x.py") == FAILING_TEST.strip()


def test_a_change_made_after_the_check_is_checked_before_it_is_merged(gated, repo):
    script, _ = gated

    def approve_after_breaking_a_test():
        # The reviewer can run commands: here something it ran left a failing test behind
        worktree = Path(WORKSPACE_OVERRIDE.get())
        (worktree / "tests" / "test_sneaky.py").write_text(FAILING_TEST)
        return '{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'

    flow = script(code=[tool_call("write_file", path="pkg/more.py", content=BIG), "Added pkg/more.py",
                        "Nothing more to do", "Nothing more to do", "Nothing more to do"],
                  code_review=[approve_after_breaking_a_test])
    flow.run("@task add twenty functions", session_id="s")
    assert content_on_origin(repo, "tests/test_sneaky.py") is None


def test_a_docs_only_change_is_merged_without_review_or_tests_and_the_event_names_only_some_of_many_files(gated, repo):
    script, agents = gated
    many = {"README.md": "# Calc\n"} | {f"docs/año {n:02}.md": "x\n" for n in range(59)}
    result, tests, files = proof_of(change(script, many, code_review=[]), "@task write the docs")
    assert result.output.startswith("Made the change")
    assert content_on_origin(repo, "README.md") == "# Calc\n"
    assert agents["code_review"].llm.messages == []
    assert tests == {"scope": "none"} and files == {"count": 60, "paths": sorted(many)[:50]}


def test_a_run_records_how_long_its_worktree_took_for_insights(gated, repo, tmp_path):
    script, _ = gated
    (repo / "draft.txt").write_text("mine\n")   # uncommitted, so there is a snapshot to time
    store = RunStore(tmp_path / "runs", "code")
    for name, reply in (("task", {"code": ["Nothing to change"]}), ("ask", {"code_ask": ["It's in pkg/calc.py:1"]})):
        flow = script(code_triage=['{"route": "%s", "confidence": 0.95, "reason": "x"}' % name], **reply)  # noqa: UP031
        record = store.create(name, "chat", "look at add", name)
        result = flow.run("look at add", session_id=name, checkpoint=record.checkpoint("coding"))
        record.finish(result.output, 0.0, result.trace)
    took = store.get("task").data["worktree_seconds"]
    # Tidying up after earlier flows goes on in the background, so it's no part of the wait
    assert took["snapshot"] > 0 and took["total"] >= took["snapshot"] - 0.002 and "tidy" not in took
    report = Report()
    report.add_runs(load_runs(tmp_path / "runs"))
    [task], [ask] = report.startup["task"], report.startup["ask"]
    assert task["worktree"] == took["total"] and 0 < task["first_model_call"] <= task["route_agent"]
    # A question has no worktree to wait for, and still counts
    assert ask["worktree"] == 0.0 and ask["route_agent"] > 0


def _add_g_while_origin_gets(script, repo, path, content):
    def finish_while_origin_moves():
        commit_on_origin(repo, path, content, "Move the origin branch")
        return "Added pkg/more.py"
    return script(code=[tool_call("write_file", path="pkg/more.py", content="def g():\n    return 1\n"),
                        finish_while_origin_moves, "I can't fix that", "I can't fix that", "I can't fix that"])


def test_failures_the_origin_branch_already_had_dont_block_a_merge_and_only_they_run_there(gated, repo, monkeypatch):
    # tests/test_calc.py fails on both sides; tests/test_fine.py passes, and has no reason to run there
    script, _ = gated
    runs, fine = noted_test_runs(monkeypatch), "def test_fine():\n    assert True\n"
    result, tests, _files = proof_of(_add_g_while_origin_gets(script, repo, "tests/test_fine.py", fine), "@task add g")
    assert content_on_origin(repo, "pkg/more.py") == "def g():\n    return 1\n" and "not merged" not in result.output
    assert content_on_origin(repo, "tests/test_fine.py") == fine
    assert git(repo, "status", "--porcelain") == "" and flow_branches(repo) == []
    on_origin = [command for label, command in runs if "on the origin branch" in label]
    assert len(on_origin) == 1 and on_origin[0].endswith(" tests/test_calc.py::test_add"), runs
    # What failed before is counted too
    assert tests == {"scope": "full", "status": "passed", "passed": 1, "failed": 1, "skipped": 0}


# What they end with: 4 (a wrong option), 2 (stopped before its first test) and 127 (no such program)
@pytest.mark.parametrize("command", [f"{sys.executable} -m pytest --no-such-option", f"{sys.executable} -m pytest",
                                     "no-such-test-program"])
def test_a_suite_that_doesnt_start_passes_neither_the_check_nor_a_merge(repo, monkeypatch, command):
    # It doesn't start on the origin branch or before the change either: that's no failure they share, but no result at all
    (repo / "conftest.py").write_text("import pytest\ndef pytest_sessionstart():\n    pytest.exit('no database')\n")
    commit_all(repo, "Stop without a database")
    monkeypatch.setenv("CODE_TEST_COMMAND", command)
    settings.set_var("TEST_SCOPE", "full")
    ctx = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check", stopped=lambda: False,
                          log=lambda line: None)
    code("baseline")("add notes", ctx)
    (repo / "pkg/more.py").write_text("x = 1\n")
    checked = json.loads(code("check")("", ctx))
    assert checked["passed"] is False and "didn't run" in checked["summary"] and "TEST_COMMAND" in checked["summary"]
    commit_all(repo, "Add more")
    git_and_checks.baselines[repo]["full_run_due"] = True
    for verify in (git_and_checks.verify_merged_tree, git_and_checks.verify_rest):
        with pytest.raises(CheckUnfinished, match="didn't run.*TEST_COMMAND"):
            verify(str(repo), ["pkg/more.py"])
        assert git_and_checks.baselines[repo]["merge_tests"]["status"] == "failed"


def test_a_suite_without_tests_passes_the_check_and_the_merge_but_is_told_as_no_tests_ran(repo, monkeypatch):
    (repo / "tests/test_calc.py").unlink()
    commit_all(repo, "Remove the only test")
    monkeypatch.setenv("CODE_TEST_COMMAND", f"{sys.executable} -m pytest -p no:cacheprovider")
    settings.set_var("TEST_SCOPE", "full")
    ctx = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "done"}, step="check", stopped=lambda: False,
                          log=lambda line: None)
    code("baseline")("add notes", ctx)
    (repo / "pkg/more.py").write_text("x = 1\n")
    checked = json.loads(code("check")("", ctx))
    info = git_and_checks.baselines[repo]
    assert checked["passed"] is True and checked["summary"] == "no tests ran"
    assert info["tests_run"] == {"scope": "none"}
    commit_all(repo, "Add more")
    info["full_run_due"] = True
    for verify in (git_and_checks.verify_merged_tree, git_and_checks.verify_rest):
        assert verify(str(repo), ["pkg/more.py"]) is None
        assert info["merge_tests"] == {"scope": "none"}
        assert info["merge_run"].endswith(": no tests ran")


def test_a_change_that_keeps_the_suite_from_starting_is_told_so_though_the_origin_branch_has_failures(repo, monkeypatch):
    # tests/test_calc.py fails there, but its tests do run
    monkeypatch.setenv("CODE_TEST_COMMAND", f"{sys.executable} -m pytest -q -p no:cacheprovider")
    (repo / "tests/conftest.py").write_text("import no_such_module\n")
    commit_all(repo, "Break the conftest")
    git_and_checks.baselines[repo] = {"full_run_due": True}
    problem = git_and_checks.verify_rest(str(repo), ["tests/conftest.py"])
    assert problem and "no_such_module" in problem


def test_a_test_that_passes_when_run_again_on_the_merged_result_is_named_as_flaky(gated, repo, tmp_path, monkeypatch):
    script, _ = gated
    runs = noted_test_runs(monkeypatch)
    ran = tmp_path / "ran-once"
    flaky = ("from pathlib import Path\n\n\ndef test_sometimes():\n"
             f"    ran = Path({str(ran)!r})\n    again = ran.exists()\n    ran.touch()\n    assert again\n")
    flow = _add_g_while_origin_gets(script, repo, "tests/test_flaky.py", flaky)
    result = flow.run("@task add g", session_id="s")
    assert content_on_origin(repo, "pkg/more.py") == "def g():\n    return 1\n", result.output
    [line] = [line for line in result.output.splitlines() if "tests/test_flaky.py::test_sometimes" in line]
    assert "flaky" in line.lower() and "test_calc" not in line
    # The failure the origin branch has too isn't run a third time
    [again] = [command for label, command in runs if "once more on the merged result" in label]
    assert again.endswith(" tests/test_flaky.py::test_sometimes")


def test_a_merge_that_breaks_the_moved_origin_branch_goes_back_to_the_lead_naming_only_what_it_breaks(gated, repo):
    # Someone else's change passes on the origin branch, and the flow's on its own; they fail once both are merged.
    # test_calc fails on the origin branch as well: it must not be blamed on the merge
    script, agents = gated
    guard = ("from pathlib import Path\n\n\ndef test_no_more_module():\n"
             "    assert not (Path(__file__).parent.parent / 'pkg' / 'more.py').exists()\n")
    _add_g_while_origin_gets(script, repo, "tests/test_guard.py", guard).run("@task add g", session_id="s")
    assert content_on_origin(repo, "pkg/more.py") is None
    assert content_on_origin(repo, "tests/test_guard.py") == guard
    told = "\n".join(str(m[-1].content) for m in agents["code"].llm.messages[2:])
    assert "on the merged tree and not on the origin branch: tests/test_guard.py::test_no_more_module\\n" in told   # JSON
    assert "test_calc" not in told


@pytest.mark.parametrize("said", ["merge", "merge it", "yes", "OK", " go ahead "])
def test_with_merge_approval_the_person_sees_the_change_before_it_merges(gated, repo, monkeypatch, said):
    merge_approval(monkeypatch, "ask")
    script, _ = gated
    asked = []

    def person(question, choices):
        if "Merge" in question:
            asked.append(question)
            return said
        return "yes"
    with asking(person):
        script(code=[tool_call("write_file", path="pkg/more.py", content="def g():\n    return 2\n"), "Added g"],
               code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'], code_commit=["Add g"]).run("@task add g", session_id="s")
    assert len(asked) == 1 and "pkg/more.py" in asked[0]
    assert content_on_origin(repo, "pkg/more.py") is not None


@pytest.mark.parametrize("said", ["keep going, fix the name first", "yes, but fix the name first"])
def test_an_instruction_to_the_merge_question_goes_to_the_lead(gated, repo, monkeypatch, said):
    merge_approval(monkeypatch, "ask")
    script, agents = gated
    answers = [said, "merge"]
    with asking(lambda _question, _choices: answers.pop(0)):
        result = script(code=[tool_call("write_file", path="pkg/more.py", content="def g():\n    return 2\n"), "Added g",
                              tool_call("write_file", path="pkg/more.py", content="def two():\n    return 2\n"), "Renamed"],
                        code_review=[APPROVED] * 2, code_commit=["Add g", "Rename g to two"]).run("@task add g", session_id="s")
    assert said in str(agents["code"].llm.messages[2][-1].content)
    assert answers == [] and content_on_origin(repo, "pkg/more.py") == "def two():\n    return 2\n", result.output


@pytest.mark.parametrize("scope", ["auto", "full"])
def test_related_and_other_tests_run_apart_are_counted_together(repo, scope):
    (repo / "tests/test_more.py").write_text("import pytest\n\n\ndef test_a():\n    pass\n\n\n@pytest.mark.skip\ndef test_b():\n"
                                             "    pass\n")
    related = {"passed": 2, "failed": 0, "skipped": 1}
    result = git_and_checks.suite_result(skip_files=["tests/test_calc.py"], skipped_count=3,
                                skipped_counts=related if scope == "auto" else None)
    assert result["counts"] == ({"passed": 3, "failed": 0, "skipped": 2} if scope == "auto" else {})


def test_the_checked_line_is_only_a_result_about_the_merged_files(gated, monkeypatch, tmp_path):
    monkeypatch.setattr(git_and_checks, "workspace", lambda: tmp_path)
    monkeypatch.setattr(git_and_checks, "run_program", lambda args, timeout: (0, ""))
    git_and_checks.baselines[tmp_path] = {"checked_state": "a"}
    git_and_checks.record_evidence(json.dumps({"passed": True, "command": "pytest", "summary": "1 failed, 1672 passed"}))
    assert git_and_checks.change_evidence("main") == "Checked: `pytest`: 1 failed, 1672 passed"
    # The files changed after that check and the checks that followed didn't record a result: it isn't this change's
    git_and_checks.baselines[tmp_path]["checked_state"] = "b"
    assert git_and_checks.change_evidence("main") == ""


# The person's uncommitted files: the worktree has them, and a change to them comes back uncommitted.

def test_uncommitted_files_are_in_the_worktree_and_announced_and_arent_this_requests_change(gated, repo):
    script, agents = gated
    (repo / "wip.py").write_text("x = 1\n")
    seen = []
    events = []
    look = tool_call("read_file", path="wip.py")
    result = script(
        code=[look, lambda: seen.append((Path(WORKSPACE_OVERRIDE.get() or "") / "wip.py").read_text()) or "x is 1"]
    ).run("@task look", session_id="s", on_event=events.append)
    warnings = [e["text"] for e in events if e["event"] == "warning"]
    assert any("1 uncommitted file" in w and "wip.py" in w and "includes" in w for w in warnings), warnings
    # The agent sees the person's working tree as it is, and the person's file is left alone
    assert seen == ["x = 1\n"]
    assert (repo / "wip.py").read_text() == "x = 1\n"
    assert flow_branches(repo) == []
    # Nothing changed in this request: no tests run, and the person's own file isn't checked as the agent's work
    check = next(s for s in result.trace if s["step"] == "check")
    assert "no files changed" in check["output"], check["output"]


def test_the_snapshot_keeps_tracked_files_git_ignores_but_not_untracked_ones(repo):
    skill, edited, removed = (f".modulus/skills/{name}/SKILL.md" for name in ("x", "edited", "removed"))
    for name in (skill, edited, removed):
        commit_on_origin(repo, name, "as committed\n", f"Add {name}")
    # As rewind.py does, to keep the runtime state out of `git status`: it covers the tracked skills too
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text(".modulus/\n")
    (repo / ".modulus/runs").mkdir()
    (repo / ".modulus/runs/r.json").write_text("{}")
    (repo / edited).write_text("edited, not committed\n")
    (repo / removed).unlink()
    (repo / "wip.py").write_text("x = 1\n")
    # Tracked since `git add -f`, though no commit has it yet
    (repo / ".modulus/staged.md").write_text("staged\n")
    git(repo, "add", "-f", ".modulus/staged.md")
    before = git(repo, "status", "--porcelain")

    snapshot = _snapshot_working_tree(str(repo))

    files = git(repo, "ls-tree", "-r", "--name-only", snapshot).splitlines()
    assert [f for f in files if f.startswith(".modulus/")] == [edited, skill, ".modulus/staged.md"]
    assert "wip.py" in files
    assert git(repo, "show", f"{snapshot}:{skill}") == "as committed"
    assert git(repo, "show", f"{snapshot}:{edited}") == "edited, not committed"
    # The person's own index is as it was
    assert git(repo, "status", "--porcelain") == before


def test_a_change_to_uncommitted_files_lands_in_the_working_tree_uncommitted(gated, repo):
    script, _ = gated
    (repo / "ledger").mkdir()
    (repo / "ledger" / "core.py").write_text("def compute_total(a):\n    return sum(a)\n")
    before = git(repo, "rev-parse", "HEAD")
    events = []
    renamed = "def sum_amounts(a):\n    return sum(a)\n"
    result = script(code=[tool_call("read_file", path="ledger/core.py"),
                          tool_call("write_file", path="ledger/core.py", content=renamed), "Renamed it"],
                    code_review=['{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}']
                    ).run("@task rename compute_total", session_id="s", on_event=events.append)
    # It builds on a file no commit has: applied to the working tree, for the person to commit with their own work
    assert (repo / "ledger" / "core.py").read_text() == renamed, result.output
    assert git(repo, "rev-parse", "HEAD") == before
    assert "ledger/" in git(repo, "status", "--porcelain")
    assert "working tree" in result.output and "uncommitted" in result.output
    assert flow_branches(repo) == []


def test_a_change_that_doesnt_need_uncommitted_files_is_committed_without_them(gated, repo):
    script, _ = gated
    (repo / "notes.txt").write_text("my own notes\n")
    (repo / "pkg" / "__init__.py").write_text("# edited, not committed\n")
    script(code=[tool_call("write_file", path="pkg/more.py", content="def g():\n    return 2\n"), "Added g"],
           ).run("@task add g", session_id="s")
    assert content_on_origin(repo, "pkg/more.py") == "def g():\n    return 2\n"
    # The person's uncommitted work isn't in the commit, and is still there, as it was
    assert content_on_origin(repo, "notes.txt") is None
    assert (repo / "notes.txt").read_text() == "my own notes\n"
    assert (repo / "pkg" / "__init__.py").read_text() == "# edited, not committed\n"
    assert "pkg/__init__.py" not in git(repo, "show", "--name-only", "--format=", "HEAD")
    assert flow_branches(repo) == []


def test_a_change_that_only_works_with_uncommitted_files_is_not_committed_without_them(gated, repo):
    script, _ = gated
    events = []
    (repo / "pkg" / "helper.py").write_text("def five():\n    return 5\n")
    before = git(repo, "rev-parse", "HEAD")
    test = "from pkg.helper import five\n\n\ndef test_five():\n    assert five() == 5\n"
    result = script(code=[tool_call("write_file", path="tests/test_five.py", content=test), "Added a test"],
                    ).run("@task test five()", session_id="s", on_event=events.append)
    # Committed alone, the new test would fail: pkg/helper.py is only in the person's working tree
    assert git(repo, "rev-parse", "HEAD") == before, result.output
    assert (repo / "tests" / "test_five.py").read_text() == test
    assert "uncommitted" in result.output
    assert flow_branches(repo) == []
    facts = facts_in(events)
    assert facts["merged"] is False and "applied uncommitted" in facts["why_not_merged"], facts
