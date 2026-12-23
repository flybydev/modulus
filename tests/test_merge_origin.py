# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""merge_to_origin (detached HEAD, checks on a moved main) and saved permission rules."""

import json
import subprocess

from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from tests.test_code import code


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _worktree(repo, tmp_path):
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "flow", str(wt))
    return wt


def _merge(repo, wt):
    tokens = [(ORIGIN_WORKSPACE, ORIGIN_WORKSPACE.set(str(repo))),
              (ORIGIN_BRANCH, ORIGIN_BRANCH.set(_git(repo, "branch", "--show-current"))),
              (WORKSPACE_OVERRIDE, WORKSPACE_OVERRIDE.set(str(wt)))]
    try:
        return code("merge_to_origin")()
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def test_detached_head_commit_is_merged_not_stranded(repo, tmp_path):
    wt = _worktree(repo, tmp_path)
    _git(wt, "checkout", "-q", "--detach")
    (wt / "new.txt").write_text("x\n")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "detached work")
    sha = _git(wt, "rev-parse", "HEAD")
    result = _merge(repo, wt)
    assert "failed" not in result.lower(), result
    assert (repo / "new.txt").exists()
    _git(repo, "merge-base", "--is-ancestor", sha, "HEAD")


def test_moved_main_with_broken_merge_is_undone(repo, tmp_path):
    (repo / "a.toml").write_text('name = "a"\n\n\n\n\n\n\n\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a")
    wt = _worktree(repo, tmp_path)
    # Each side adds the same key on a different line: each is valid, the merge has a duplicate.
    (wt / "a.toml").write_text('name = "a"\nhooks = true\n\n\n\n\n\n\n')
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "branch edit")
    (repo / "a.toml").write_text('name = "a"\n\n\n\n\n\n\nhooks = true\n')
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "main edit")
    before = _git(repo, "rev-parse", "HEAD")
    result = _merge(repo, wt)
    assert "doesn't parse" in result and "not touched" in result, result
    assert _git(repo, "rev-parse", "HEAD") == before
    assert _git(repo, "branch", "--list", "flow")


def _diverge(repo, tmp_path):
    wt = _worktree(repo, tmp_path)
    (wt / "b.txt").write_text("b\n")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "branch")
    (repo / "c.txt").write_text("c\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "main moved")
    return wt


def test_moved_main_with_failing_checks_is_not_merged(repo, tmp_path, monkeypatch):
    wt = _diverge(repo, tmp_path)
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "false")
    before = _git(repo, "rev-parse", "HEAD")
    result = _merge(repo, wt)
    assert "fails on the merged tree" in result, result
    assert _git(repo, "rev-parse", "HEAD") == before
    assert not (repo / "b.txt").exists()
    assert _git(repo, "branch", "--list", "flow")


def test_moved_main_with_failing_tests_is_not_merged(repo, tmp_path, monkeypatch):
    wt = _diverge(repo, tmp_path)
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "[]")
    monkeypatch.setenv("CODE_TEST_COMMAND", "false")
    before = _git(repo, "rev-parse", "HEAD")
    result = _merge(repo, wt)
    assert "tests fail on the merged tree" in result, result
    assert _git(repo, "rev-parse", "HEAD") == before


def test_fast_forward_skips_the_check(repo, tmp_path):
    from modulus.core.worktree import merge_flow_branch
    wt = _worktree(repo, tmp_path)
    (wt / "b.txt").write_text("b\n")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "branch")

    def boom(folder, changed):
        raise AssertionError("verify must not run when main did not move")

    ok, msg = merge_flow_branch(str(repo), _git(repo, "branch", "--show-current"), "flow",
                                worktree=str(wt), verify=boom)
    assert ok, msg
    assert (repo / "b.txt").exists()


def test_saved_program_name_matches_the_path_it_is_invoked_by():
    matches = code("_matches")
    assert matches("scripts/check.sh --fast", "check.sh")
    assert matches("./check.sh", "check.sh")
    assert matches("check.sh", "check.sh")
    assert matches("scripts/check.sh", "scripts/check.sh")
    assert not matches("other/check.sh", "scripts/check.sh")
    assert not matches("scripts/check.sh.bak", "check.sh")


def test_a_snapshot_commit_is_never_merged_even_when_no_base_is_given(repo, tmp_path):
    """A home project's code from before snapshots passes no base: the person's untracked files stay uncommitted."""
    from modulus.core.worktree import SNAPSHOT_MESSAGE, merge_flow_branch

    (repo / "IDEAS.md").write_text("my notes\n")            # untracked in the person's checkout
    wt = _worktree(repo, tmp_path)
    (wt / "IDEAS.md").write_text("my notes\n")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", SNAPSHOT_MESSAGE)
    (wt / "new.txt").write_text("the work\n")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "the work")
    ok, message = merge_flow_branch(str(repo), _git(repo, "branch", "--show-current"), "flow", worktree=str(wt))
    assert ok, message
    assert (repo / "new.txt").exists()
    assert "IDEAS.md" not in _git(repo, "ls-files")         # still the person's, uncommitted
    assert SNAPSHOT_MESSAGE not in _git(repo, "log", "--format=%s")


def test_a_merge_refused_by_the_persons_checkout_answers_instead_of_sending_the_lead_back(repo, tmp_path):
    """The lead can't fix the person's own files in the way: the answer goes out, saying where the work is kept."""
    (repo / "notes.md").write_text("the person's own notes\n")      # untracked in their checkout
    wt = _worktree(repo, tmp_path)
    tokens = [(ORIGIN_WORKSPACE, ORIGIN_WORKSPACE.set(str(repo))),
              (ORIGIN_BRANCH, ORIGIN_BRANCH.set(_git(repo, "branch", "--show-current"))),
              (WORKSPACE_OVERRIDE, WORKSPACE_OVERRIDE.set(str(wt)))]
    try:
        from types import SimpleNamespace

        lead = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "Here is the analysis."}, step="check")
        code("baseline")("write notes", lead)
        (wt / "notes.md").write_text("the agent's notes\n")         # the change adds the same file
        assert json.loads(code("check")("", lead))["passed"]
        report = json.loads(code("merge")("", SimpleNamespace(outputs=lead.outputs, step="merge")))
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
    assert report["verdict"] == "nothing", report
    assert report["answer"].startswith("Here is the analysis.") and "Not merged yet" in report["answer"]
    assert (repo / "notes.md").read_text() == "the person's own notes\n"


def _steps(repo, wt):
    """Run the flow's baseline, check and merge steps on `wt` for a request; returns run(request, change)."""
    from types import SimpleNamespace

    def run(request, change=None):
        tokens = [(ORIGIN_WORKSPACE, ORIGIN_WORKSPACE.set(str(repo))),
                  (ORIGIN_BRANCH, ORIGIN_BRANCH.set(_git(repo, "branch", "--show-current"))),
                  (WORKSPACE_OVERRIDE, WORKSPACE_OVERRIDE.set(str(wt)))]
        try:
            ctx = SimpleNamespace(outputs={"route": '{"route": "task"}', "lead": "Done."}, step="check",
                                  request=request)
            code("baseline")(request, ctx)
            if change:
                change()
            assert json.loads(code("check")("", ctx))["passed"]
            ctx.step = "merge"
            return json.loads(code("merge")("", ctx))
        finally:
            for var, token in reversed(tokens):
                var.reset(token)
    return run


def test_a_request_that_says_not_to_commit_leaves_its_change_uncommitted(repo, tmp_path):
    wt = _worktree(repo, tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    report = _steps(repo, wt)("Write IDEAS.md with your analysis (do not commit, no need to run tests)",
                              lambda: (wt / "IDEAS.md").write_text("ideas\n"))
    assert report["verdict"] == "nothing" and "uncommitted, as you asked: IDEAS.md" in report["answer"], report
    assert _git(repo, "rev-parse", "HEAD") == head                  # nothing committed or merged
    assert (repo / "IDEAS.md").read_text() == "ideas\n"
    assert "?? IDEAS.md" in _git(repo, "status", "--porcelain")
    assert not _git(repo, "branch", "--list", "flow")               # nothing left to carry into the next request


def test_earlier_unmerged_work_waits_until_asked_for(repo, tmp_path):
    wt = _worktree(repo, tmp_path)
    (wt / "earlier.txt").write_text("from an earlier request\n")    # left unmerged on the branch
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "earlier work")
    head = _git(repo, "rev-parse", "HEAD")
    run = _steps(repo, wt)
    report = run("What does calc.py do?")                            # changes nothing itself
    assert report["verdict"] == "nothing" and "Earlier unmerged work is still on flow" in report["answer"], report
    assert _git(repo, "rev-parse", "HEAD") == head
    assert run("merge it")["verdict"] == "merged"
    assert (repo / "earlier.txt").exists()
