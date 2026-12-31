# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The person's uncommitted files: the worktree has them, and a change to them comes back uncommitted."""
from pathlib import Path

from modulus.core.git.worktree import _snapshot_working_tree
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from tests.support.coding_flow import facts_in
from tests.support.fakes import tool_call
from tests.support.git_repos import commit_on_origin, content_on_origin, flow_branches, git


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
