# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""merge_to_origin (detached HEAD, checks on a moved main) and saved permission rules."""

import json
import subprocess

import pytest

from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from tests.test_code import code

code("permit")    # loads the code agent's functions, so that tests without a repository can import code_tools too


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


@pytest.mark.parametrize("snapshot", [False, True])
def test_what_the_check_left_is_verified_against_the_origin_branch_without_its_hooks(repo, tmp_path, snapshot):
    """However many commits the change has, its first one must not pass for the origin branch's own state."""
    from modulus.core.worktree import SNAPSHOT_MESSAGE, merge_flow_branch

    wt, base = _worktree(repo, tmp_path), None
    if snapshot:
        (repo / "ideas.txt").write_text("my notes\n")
        _commit(wt, SNAPSHOT_MESSAGE, ideas="my notes\n")
        base = _git(wt, "rev-parse", "HEAD")
    _commit(wt, "first", first="1\n")
    _commit(wt, "second", second="2\n")
    ran = tmp_path / "hook-ran"
    hook = repo / ".git" / "hooks" / "post-merge"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch '{ran}'\n")
    hook.chmod(0o755)
    head, seen = _git(repo, "rev-parse", "HEAD"), []

    def verify(folder, changed):
        seen.append((_git(folder, "rev-parse", "HEAD^1"), sorted(changed), ran.exists()))
    ok, msg = merge_flow_branch(str(repo), _git(repo, "branch", "--show-current"), "flow", worktree=str(wt),
                                verify=verify, verify_rest=verify, base=base)
    assert ok, msg
    assert seen == [(head, ["first.txt", "second.txt"], False)]
    assert _git(repo, "log", "--format=%s", "-2").split() == ["second", "first"]     # no merge commit of the check's


def test_a_merge_stopped_while_git_writes_the_files_leaves_none_of_them(repo, tmp_path):
    from modulus.core.resources.agent import Stopped
    from modulus.core.worktree import merge_flow_branch

    (repo / ".gitattributes").write_text("*.slow filter=slow\n")
    _git(repo, "add", ".gitattributes")
    _git(repo, "commit", "-qm", "attributes")
    wt = _worktree(repo, tmp_path)
    (wt / "new").mkdir()
    (wt / "new" / "a.txt").write_text("a\n")
    (wt / "new" / "z.slow").write_text("z\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "the work")
    # Git writes new/a.txt, then waits on the filter for new/z.slow, before it writes its index or moves the branch
    _git(repo, "config", "filter.slow.smudge", "sleep 30; cat")
    (repo / "staged.txt").write_text("the person's\n")
    _git(repo, "add", "staged.txt")
    head, status = _git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain")
    with pytest.raises(Stopped):
        merge_flow_branch(str(repo), _git(repo, "branch", "--show-current"), "flow", worktree=str(wt),
                          stopped=lambda: (repo / "new" / "a.txt").exists())
    assert _git(repo, "rev-parse", "HEAD") == head and _git(repo, "status", "--porcelain") == status == "A  staged.txt"
    assert not (repo / "new").exists() and not _git(repo, "stash", "list")
    assert not (repo / ".git" / "index.lock").exists()
    assert _git(repo, "show", "flow:new/a.txt") == "a"


def _commit(cwd, message, **files):
    """Write `files` (stem=text, as stem.txt) and commit only them."""
    for stem, text in files.items():
        (cwd / f"{stem}.txt").write_text(text)
        _git(cwd, "add", f"{stem}.txt")
    _git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)


def _merge_main_in(repo, wt):
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-edit",
         _git(repo, "branch", "--show-current"))


def _branch_that_merged_main(repo, tmp_path, monkeypatch, snapshot):
    """
    A flow branch with one commit of work and a merge of main, which had moved. With `snapshot`, the branch started
    from the person's checkout with an untracked file in it, as _flow_worktree makes it.
    """
    from modulus.core.worktree import SNAPSHOT_MESSAGE

    monkeypatch.setenv("CODE_CHECK_COMMANDS", "[]")
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    _commit(repo, "shared file", shared="one\ntwo\nthree\n")
    wt = _worktree(repo, tmp_path)
    if snapshot:
        (repo / "ideas.txt").write_text("my notes\n")
        _commit(wt, SNAPSHOT_MESSAGE, ideas="my notes\n")
    _commit(wt, "Add the work\n\nWhy it was needed.", work="work\n", shared="one\ntwo\nthree by the branch\n")
    _commit(repo, "main moved", main="main\n")
    _merge_main_in(repo, wt)
    return wt


def _assert_landed_as_one_commit(repo, before, result):
    assert "failed" not in result.lower() and "uncommitted" not in result, result
    assert _git(repo, "rev-parse", "HEAD^@") == before          # one new commit, with main's old tip its only parent
    assert _git(repo, "diff", "--name-only", before, "HEAD").split() == ["shared.txt", "work.txt"]
    assert _git(repo, "show", "HEAD:shared.txt") == "one\ntwo\nthree by the branch"
    assert _git(repo, "log", "-1", "--format=%B") == "Add the work\n\nWhy it was needed."
    assert _git(repo, "log", "-1", "--format=%an <%ae>") == "t <t@t>"
    assert not _git(repo, "branch", "--list", "flow")


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_branch_that_merged_main_lands_as_one_commit(repo, tmp_path, monkeypatch, snapshot):
    wt = _branch_that_merged_main(repo, tmp_path, monkeypatch, snapshot)
    before = _git(repo, "rev-parse", "HEAD")
    merged_tree = _git(wt, "rev-parse", "HEAD^{tree}")
    _assert_landed_as_one_commit(repo, before, _merge(repo, wt))
    if snapshot:
        assert _git(repo, "status", "--porcelain") == "?? ideas.txt"        # still the person's, uncommitted
    else:
        assert _git(repo, "rev-parse", "HEAD^{tree}") == merged_tree


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_branch_that_merged_main_lands_on_a_main_that_moved_again(repo, tmp_path, monkeypatch, snapshot):
    wt = _branch_that_merged_main(repo, tmp_path, monkeypatch, snapshot)
    _commit(repo, "main moved again", later="later\n", main="main, edited since\n")
    before = _git(repo, "rev-parse", "HEAD")
    _assert_landed_as_one_commit(repo, before, _merge(repo, wt))
    assert (repo / "main.txt").read_text() == "main, edited since\n"


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_branch_that_merged_main_and_conflicts_with_it_is_reported(repo, tmp_path, monkeypatch, snapshot):
    """A conflict with main is the lead's to fix, not blamed on the person's uncommitted files."""
    wt = _branch_that_merged_main(repo, tmp_path, monkeypatch, snapshot)
    _commit(repo, "main edits the same line", shared="one\ntwo\nthree by main\n")
    before, status = _git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain")
    result = _merge(repo, wt)
    assert result.startswith("Merge failed: Merge conflict") and "shared.txt" in result, result
    assert _git(repo, "rev-parse", "HEAD") == before
    assert _git(repo, "status", "--porcelain") == status
    assert (repo / "shared.txt").read_text() == "one\ntwo\nthree by main\n"
    assert _git(repo, "branch", "--list", "flow")


def test_files_the_person_committed_since_stay_when_a_branch_that_merged_main_lands(repo, tmp_path, monkeypatch):
    """The snapshot's files are on main by now: leaving the snapshot out must not take them off it."""
    wt = _branch_that_merged_main(repo, tmp_path, monkeypatch, snapshot=True)
    _commit(repo, "my ideas", ideas="my notes\n")
    before = _git(repo, "rev-parse", "HEAD")
    _assert_landed_as_one_commit(repo, before, _merge(repo, wt))
    assert (repo / "ideas.txt").read_text() == "my notes\n"


def test_work_on_uncommitted_files_goes_to_the_checkout_when_the_branch_merged_main(repo, tmp_path, monkeypatch):
    wt = _branch_that_merged_main(repo, tmp_path, monkeypatch, snapshot=True)
    _commit(wt, "Extend the ideas", ideas="my notes\nand the agent's\n")
    before = _git(repo, "rev-parse", "HEAD")
    result = _merge(repo, wt)
    assert result.startswith("Applied the change to your working tree, uncommitted"), result
    assert "main.txt" not in result                             # main's own change isn't part of the branch's
    assert _git(repo, "rev-parse", "HEAD") == before
    assert (repo / "ideas.txt").read_text() == "my notes\nand the agent's\n"
    assert (repo / "work.txt").read_text() == "work\n"


def test_several_commits_around_merges_of_main_are_named_in_the_one_that_lands(repo, tmp_path, monkeypatch):
    wt = _branch_that_merged_main(repo, tmp_path, monkeypatch, snapshot=False)
    _commit(wt, "Extend the work\n\nCo-authored-by: A <a@a>", work="work\nmore\n")
    _commit(repo, "main moved again", later="later\n")
    _merge_main_in(repo, wt)
    before = _git(repo, "rev-parse", "HEAD")
    result = _merge(repo, wt)
    assert "failed" not in result.lower(), result
    assert _git(repo, "rev-parse", "HEAD^@") == before
    assert _git(repo, "log", "-1", "--format=%B") == ("Add the work\n\nWhy it was needed.\n\nAlso:\n- Extend the work"
                                                      "\n\nCo-authored-by: A <a@a>")


@pytest.mark.parametrize("work_first", [False, True])
def test_a_branch_that_merged_commits_main_does_not_have_keeps_their_history(repo, tmp_path, monkeypatch, work_first):
    """origin/main ahead of the local main, or another feature branch: squashing would copy those commits."""
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "[]")
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    wt = _worktree(repo, tmp_path)
    upstream = tmp_path / "upstream"
    _git(repo, "worktree", "add", "-q", "-b", "upstream", str(upstream))
    _commit(upstream, "someone else's work", theirs="theirs\n")
    theirs = _git(upstream, "rev-parse", "HEAD")
    if work_first:
        _commit(wt, "the work", work="work\n")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "merge", "-q", "--no-ff", "--no-edit", "upstream")
    if not work_first:
        _commit(wt, "the work", work="work\n")
    tip = _git(wt, "rev-parse", "HEAD")
    result = _merge(repo, wt)
    assert "failed" not in result.lower(), result
    assert _git(repo, "rev-parse", "HEAD") == tip
    assert theirs in _git(repo, "rev-list", "HEAD").split()


@pytest.mark.parametrize("moved", [False, True])
def test_a_branch_without_merge_commits_lands_with_its_own_commits(repo, tmp_path, monkeypatch, moved):
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "[]")
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    wt = _worktree(repo, tmp_path)
    _commit(wt, "first", first="1\n")
    _commit(wt, "second", second="2\n")
    tip = _git(wt, "rev-parse", "HEAD")
    if moved:
        _commit(repo, "main moved", main="main\n")
    before = _git(repo, "rev-parse", "HEAD")
    result = _merge(repo, wt)
    assert "failed" not in result.lower(), result
    assert _git(repo, "log", "--no-merges", "--format=%s", f"{before}..HEAD").split() == ["second", "first"]
    assert _git(repo, "rev-parse", "HEAD^@" if moved else "HEAD").split() == ([before, tip] if moved else [tip])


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


def _steps(repo, wt, base=None):
    """
    Run the flow's baseline, check and merge steps on `wt` for a request; returns run(request, change). `base` is the
    snapshot of the person's uncommitted files the worktree started from, if it did.
    """
    from types import SimpleNamespace

    def run(request, change=None):
        tokens = [(ORIGIN_BASE, ORIGIN_BASE.set(base)),
                  (ORIGIN_WORKSPACE, ORIGIN_WORKSPACE.set(str(repo))),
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


@pytest.mark.parametrize("asked", ["do not commit", "don\u2019t commit", "commit nothing", "never commit it"])
def test_a_request_that_says_not_to_commit_leaves_its_change_uncommitted(repo, tmp_path, asked):
    wt = _worktree(repo, tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    report = _steps(repo, wt)(f"Write IDEAS.md with your analysis ({asked}, no need to run tests)",
                              lambda: (wt / "IDEAS.md").write_text("ideas\n"))
    assert report["verdict"] == "nothing" and "uncommitted, as you asked: IDEAS.md" in report["answer"], report
    assert _git(repo, "rev-parse", "HEAD") == head                  # nothing committed or merged
    assert (repo / "IDEAS.md").read_text() == "ideas\n"
    assert "?? IDEAS.md" in _git(repo, "status", "--porcelain")
    assert not _git(repo, "branch", "--list", "flow")               # nothing left to carry into the next request


def _started(repo, tmp_path, monkeypatch, snapshot):
    """A flow worktree and its base, made with an untracked file in the person's checkout when `snapshot`."""
    from modulus.core.worktree import SNAPSHOT_MESSAGE

    monkeypatch.setenv("CODE_CHECK_COMMANDS", "[]")
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    _commit(repo, "shared file", shared="one\ntwo\nthree\n")
    wt = _worktree(repo, tmp_path)
    if not snapshot:
        return wt, None
    (repo / "ideas.txt").write_text("my notes\n")
    _commit(wt, SNAPSHOT_MESSAGE, ideas="my notes\n")
    return wt, _git(wt, "rev-parse", "HEAD")


def _work_and_merge_main(repo, wt, conflict, commit=True):
    """Work on the branch, main moving and adding a file, and main merged in, with a conflict resolved if asked."""
    _commit(wt, "Add the work", work="work\n", shared="one\ntwo\nthree by the branch\n")
    _commit(repo, "main moved", main="main\n", **({"shared": "one\ntwo\nthree by main\n"} if conflict else {}))
    merged = subprocess.run(["git", "merge", "-q", "--no-commit", _git(repo, "branch", "--show-current")], cwd=wt,
                            capture_output=True, text=True)
    assert (merged.returncode != 0) is conflict, merged.stderr
    if conflict:
        (wt / "shared.txt").write_text("one\ntwo\nthree by both\n")
        _git(wt, "add", "shared.txt")
    if commit:
        _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--no-edit")


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("snapshot", [False, True])
def test_a_change_left_uncommitted_holds_only_the_branchs_work_when_it_merged_main(repo, tmp_path, monkeypatch,
                                                                                   snapshot, conflict):
    """The files main added are in the checkout already: a patch from the branch's old base can't apply there."""
    wt, base = _started(repo, tmp_path, monkeypatch, snapshot)
    report = _steps(repo, wt, base)("Do the work, but don't commit", lambda: _work_and_merge_main(repo, wt, conflict))
    assert "uncommitted, as you asked: shared.txt, work.txt." in report["answer"], report
    assert _git(repo, "log", "-1", "--format=%s") == "main moved"
    assert _git(repo, "status", "--porcelain").split("\n") == [
        "M shared.txt", *(["?? ideas.txt"] if snapshot else []), "?? work.txt"]
    assert (repo / "shared.txt").read_text() == f"one\ntwo\nthree by {'both' if conflict else 'the branch'}\n"
    assert not _git(repo, "branch", "--list", "flow")


def test_a_change_left_uncommitted_that_conflicts_with_main_stays_on_its_branch(repo, tmp_path, monkeypatch):
    wt, base = _started(repo, tmp_path, monkeypatch, snapshot=True)

    def change():
        _work_and_merge_main(repo, wt, conflict=False)
        _commit(repo, "main edits the same line", shared="one\ntwo\nthree by main\n")
    report = _steps(repo, wt, base)("Do the work, but don't commit", change)
    assert "failed: Merge conflict" in report["answer"] and report["answer"].endswith("It's kept on branch flow."), report
    assert _git(repo, "status", "--porcelain") == "?? ideas.txt"
    assert _git(repo, "branch", "--list", "flow")


@pytest.mark.parametrize("left_over", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("snapshot", [False, True])
def test_the_flow_lands_only_the_branchs_work_when_it_merged_main(repo, tmp_path, monkeypatch, snapshot, conflict,
                                                                  left_over):
    """`left_over`: the run stopped before the merge of main was committed, so its worktree's closing did that."""
    from modulus.core.worktree import LEFTOVER_MESSAGE, _commit_leftovers

    wt, base = _started(repo, tmp_path, monkeypatch, snapshot)
    # A new dotfile of the change's own would be left out of the commit: main's isn't new
    (repo / ".mainrc").write_text("main's\n")
    _git(repo, "add", ".mainrc")

    def change():
        _work_and_merge_main(repo, wt, conflict, commit=not left_over)
        if left_over:
            (wt / ".scratch").write_text("the agent's\n")
            assert _commit_leftovers(str(wt), "flow", f"{LEFTOVER_MESSAGE} r1") is None
    report = _steps(repo, wt, base)("Do the work", change)
    assert report["merge"]["merged"], report
    assert _git(repo, "log", "--format=%s", "-3").split("\n")[1] == "main moved"    # one commit on main's tip
    assert _git(repo, "diff", "--name-only", "HEAD~1", "HEAD").split() == ["shared.txt", "work.txt"]
    assert LEFTOVER_MESSAGE not in _git(repo, "log", "-1", "--format=%B")
    assert _git(repo, "status", "--porcelain").split("\n") == [
        line for line, there in (("?? .scratch", left_over), ("?? ideas.txt", snapshot)) if there] or [""]


def _checkout(repo):
    """What a refused merge must leave as it was: main's tip, git's view of the checkout, every file and the stash."""
    files = {path.name: path.read_text() for path in repo.glob("*.txt")}
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain"), files, _git(repo, "stash", "list")


def _settle_with_main(repo, wt, **files):
    """What the lead does about a conflict: merge main into the branch, with `files` (stem=text) as the resolution."""
    subprocess.run(["git", "merge", "-q", "--no-commit", _git(repo, "branch", "--show-current")], cwd=wt,
                   capture_output=True)
    _commit(wt, "Merge main into flow", **files)


def test_a_conflict_with_main_goes_to_the_lead_whatever_untracked_file_the_person_has(repo, tmp_path, monkeypatch):
    wt, base = _started(repo, tmp_path, monkeypatch, snapshot=True)
    run = _steps(repo, wt, base)
    _commit(repo, "main edits the same line", shared="one\ntwo\nthree by main\n")
    before = _checkout(repo)
    report = run("Do the work", lambda: _commit(wt, "Add the work", shared="one\ntwo\nthree by the branch\n"))
    assert report["verdict"] == "fix", report
    assert report["reason"].startswith("Merge conflict merging flow into"), report
    assert "shared.txt" in report["reason"] and "ideas.txt" not in report["reason"]
    assert "uncommitted" not in report["reason"]
    assert _checkout(repo) == before and _git(repo, "branch", "--list", "flow")

    report = run("Settle it", lambda: _settle_with_main(repo, wt, shared="one\ntwo\nthree by both\n"))
    assert report["merge"].get("merged"), report
    assert _git(repo, "show", "HEAD:shared.txt") == "one\ntwo\nthree by both"
    assert _git(repo, "status", "--porcelain") == "?? ideas.txt"


@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("edited_since", [False, True])
def test_a_change_to_the_persons_uncommitted_edits_is_theirs_to_commit(repo, tmp_path, monkeypatch, moved, edited_since):
    """Also when main moved in other files. Edits they made to the same lines since are in the way, and stay."""
    from modulus.core.worktree import SNAPSHOT_MESSAGE

    wt, _ = _started(repo, tmp_path, monkeypatch, snapshot=False)
    (repo / "shared.txt").write_text("one\ntwo\nthree by me\n")
    _commit(wt, SNAPSHOT_MESSAGE, shared="one\ntwo\nthree by me\n")
    run = _steps(repo, wt, _git(wt, "rev-parse", "HEAD"))
    if moved:
        _commit(repo, "main moved", main="main\n")
    if edited_since:
        (repo / "shared.txt").write_text("one\ntwo\nthree by me, again\n")
    before = _checkout(repo)
    report = run("Do the work", lambda: _commit(wt, "Add the work", shared="one\ntwo\nthree by me and the agent\n"))
    why = "it changes files that only your uncommitted work has"
    if edited_since:
        assert report["verdict"] == "nothing" and not report["merge"]["merged"], report
        assert f"Not merged yet: The change needs your uncommitted files ({why})" in report["answer"], report
        assert _checkout(repo) == before and _git(repo, "branch", "--list", "flow")
    else:
        assert f"Applied the change to your working tree, uncommitted (shared.txt): {why}." in report["answer"], report
        assert _git(repo, "rev-parse", "HEAD") == before[0]
        assert (repo / "shared.txt").read_text() == "one\ntwo\nthree by me and the agent\n"


@pytest.mark.parametrize("same_file", [False, True])
def test_a_change_that_conflicts_with_main_and_needs_uncommitted_files_goes_to_the_lead_first(repo, tmp_path, monkeypatch,
                                                                                              same_file):
    """The person's files are left alone until main's conflict is settled; then the change is applied to them."""
    from modulus.core.worktree import SNAPSHOT_MESSAGE

    wt, base = _started(repo, tmp_path, monkeypatch, snapshot=not same_file)
    mine = "one" if not same_file else "one by me"
    if same_file:
        _commit(wt, SNAPSHOT_MESSAGE, shared="one by me\ntwo\nthree\n")
        base = _git(wt, "rev-parse", "HEAD")
    _commit(repo, "main edits the same line", shared="one\ntwo\nthree by main\n")
    (repo / "shared.txt").write_text(f"{mine}\ntwo\nthree by main\n")
    run, before = _steps(repo, wt, base), _checkout(repo)

    def change():
        if same_file:
            _commit(wt, "Add the work", shared="one by me and the agent\ntwo\nthree by the branch\n")
        else:
            # The first commit alone fails only for want of the person's file
            _commit(wt, "Extend the ideas", ideas="my notes\nand the agent's\n")
            _commit(wt, "Add the work", shared="one\ntwo\nthree by the branch\n")
    report = run("Do the work", change)
    assert report["verdict"] == "fix" and report["reason"].startswith("Merge conflict merging flow into"), report
    assert "shared.txt" in report["reason"] and "ideas.txt" not in report["reason"], report
    assert _checkout(repo) == before and _git(repo, "branch", "--list", "flow")

    settled = f"{mine} and the agent\ntwo\nthree by both\n" if same_file else "one\ntwo\nthree by both\n"
    report = run("Settle it", lambda: _settle_with_main(repo, wt, shared=settled))
    assert "Applied the change to your working tree, uncommitted" in report["answer"], report
    assert _git(repo, "rev-parse", "HEAD") == before[0]
    assert (repo / "shared.txt").read_text() == settled
    if not same_file:
        assert (repo / "ideas.txt").read_text() == "my notes\nand the agent's\n"


def test_a_change_lands_on_a_main_that_moved_without_the_persons_untracked_file(repo, tmp_path, monkeypatch):
    wt, base = _started(repo, tmp_path, monkeypatch, snapshot=True)
    _commit(repo, "main moved", main="main\n")
    report = _steps(repo, wt, base)("Do the work", lambda: _commit(wt, "Add the work", work="work\n"))
    assert report["merge"].get("merged"), report
    assert _git(repo, "show", "--name-only", "--format=", "HEAD") == "work.txt"
    assert _git(repo, "status", "--porcelain") == "?? ideas.txt"


@pytest.mark.parametrize("request_text, changed, asks", [
    ("Write it up, don't commit", ["a.py"], True), ("do not commit this.", ["a.py"], True),
    ("Do not commit the changes yet", ["a.py"], True), ("do not commit. Then stop", ["a.py"], True),
    ("don't commit anything, e.g. notes", ["a.py"], True), ("don't commit e.g. for a demo", ["a.py"], True),
    ("don't commit and/or push", ["a.py"], True), ("leave it uncommitted", ["a.py"], True),
    ("no commits please", ["a.py"], True), ("without committing", ["a.py"], True),
    ("do not commit uv.lock", ["a.py"], False), ("Do not commit `uv.lock` (it's untracked).", ["a.py"], False),
    ("don't commit uv.lock, .env or build/. Fix the bug", ["src/a.py"], False),
    ("do not commit uv.lock, and do not commit this either", ["a.py"], True),
    # A file the change did touch: committing it would go against the request
    ("write IDEAS.md, do not commit IDEAS.md", ["IDEAS.md"], True), ("do not commit uv.lock", ["sub/uv.lock"], True),
    ("do not commit uv.lock or build/", ["build/out.js"], True), ("do not commit pkg/uv.lock", ["uv.lock"], False),
    ("merge it when it's done", ["a.py"], False),
])
def test_which_requests_ask_for_the_change_not_to_be_committed(request_text, changed, asks):
    from code_tools import git_flow

    assert git_flow._asks_not_to_commit(request_text, changed) is asks


@pytest.mark.parametrize("request_text, changed, asks", [
    # What a real request said, whose whole change was left uncommitted
    ("Let the flow merge.\nAlso: an untracked uv.lock appeared in /home/me/project. If one of your commands made it (uv run / "
     "uv sync), say so in your report and don't run that again; don't commit it. Report the commit.", ["a.py"], False),
    ("uv.lock is untracked, so don't commit it. Fix the bug", ["a.py"], False),
    ("There's an untracked `uv.lock`. Leave it uncommitted.", ["a.py"], False),
    ("do not commit the untracked uv.lock", ["a.py"], False), ("don't commit your local uv.lock file", ["a.py"], False),
    # A kind of file rather than a name
    ("Fix the bug. Don't commit untracked files", ["a.py"], False),
    ("Fix the bug, but do not commit any of the untracked files.", ["a.py"], False),
    ("Fix the bug without committing local files", ["a.py"], False),
    ("don't commit the stray file", ["a.py"], False), ("don't commit generated files, and run the tests", ["a.py"], False),
    ("Don't commit the lockfile", ["a.py"], False), ("don't commit lock files", ["block.py", "locks/a.py"], False),
    ("Don't commit the lockfile", ["a.py", "web/package-lock.json"], True), ("don't commit the lock file", ["uv.lock"], True),
    ("don't commit untracked files (like uv.lock)", ["a.py"], False),
    ("don't commit untracked files such as notes.md", ["a.py", "notes.md"], True),
    ("don't commit untracked files or the change", ["a.py"], True),
    ("don't commit untracked files. Don't commit the change either", ["a.py"], True),
    ("don't commit any files", ["a.py"], True), ("don't commit the local changes", ["a.py"], True),
    ("don't commit this", ["a.py"], True), ("don't commit the change", ["a.py"], True),
    # Here "it" is the change, or may be: it's left uncommitted
    ("There's an untracked uv.lock. Fix the parser but don't commit it", ["a.py"], True),
    ("There's an untracked uv.lock. Fix the parser. Don't commit it.", ["a.py"], True),
    ("There's an untracked uv.lock, so fix the parser, but don't commit it", ["a.py"], True),
    ("There's an untracked uv.lock so fix the parser but don't commit it", ["a.py"], True),
    ("There's an untracked uv.lock, ignore it. Fix b.py and don't commit it", ["a.py"], True),
    ("There's an untracked uv.lock.\nDon't commit it", ["a.py"], True),
    ("The error is in log.txt. Don't commit it", ["a.py"], True),
    ("uv.lock is untracked, don't commit it", ["uv.lock"], True),
    ("uv.lock is untracked, don't commit it. Don't commit the fix either", ["a.py"], True),
])
def test_not_committing_it_can_mean_an_untracked_file_rather_than_the_change(request_text, changed, asks):
    from code_tools import git_flow

    assert git_flow._asks_not_to_commit(request_text, changed) is asks


FILES_NOT_TO_COMMIT = ["uv.lock", "untracked files", "the lockfile", "untracked files (like uv.lock)", "`uv.lock` (it's untracked)",
                       "the untracked files in the checkout", "uv.lock, .env or build/", "untracked files and the lockfile"]


@pytest.mark.parametrize("files", FILES_NOT_TO_COMMIT)
@pytest.mark.parametrize("more, asks", [
    # The change is asked to be kept back too, or may be
    (" and the change", True), (", the change", True), (" & the change", True), (" plus the change", True),
    (" or the change", True), (", or anything else", True), (" and this", True), (" and it", True), (", and my edits.", True),
    (" and the rest", True), (" and also your changes", True), (", nor any of your work", True), (" and other changes", True),
    (" and edits you make", True), (" as well as the fix", True), (" and everything else", True), (" or merge", True),
    (" and the docs and the change", True), (" and\nthe change", True), (" and parser changes", True), (", parser changes", True),
    (" and refactorings", True), (", refactorings", True), (" and test code", True), (" and work in progress", True),
    (" and work on the parser", True), (" and build output", True), (", clean up changes", True), ("; and the change", True),
    (" (or the change)", True), (" lying around and the change", True), (", it's mine, and the change", True),
    (", which is mine, or the change", True), (", if any, and the change", True),
    # Only the files: what follows is another instruction, or about them
    ("", False), (". The change is urgent", False), (" and run the tests", False), (", and run the tests", False),
    (", it's mine", False), (", that's mine", False), (" or push", False), (" and fix the parser", False),
    (" and check the changes", False), (", but do commit the change", False), ("\n\nFix the parser and the docs", False),
    (" and notes.md", False), (", notes.md and run the tests", False), (", it's mine, and run the tests", False),
    (", then report what you did", False), (" and don't push", False), (", please.", False), (", so leave it alone", False),
    (" and make sure the tests pass", False), (" and fix a.py", False), (", because I need it", False), (" and commit the rest", False),
])
def test_files_not_to_commit_may_be_followed_by_the_change(files, more, asks):
    from code_tools import git_flow

    assert git_flow._asks_not_to_commit(f"Fix the bug. Don't commit {files}{more}", ["a.py"]) is asks


@pytest.mark.parametrize("request_text, changed, asks", [
    ("An untracked uv.lock appeared. Don't commit it or the change", ["a.py"], True),
    ("An untracked uv.lock appeared. Don't commit it, and run the tests", ["a.py"], False),
    # Each of the files counts, whichever kind it is
    ("don't commit untracked files and notes.md", ["a.py", "notes.md"], True),
    ("don't commit notes.md or the lockfile", ["a.py", "uv.lock"], True),
    ("don't commit local file changes", ["a.py"], True),
])
def test_each_thing_not_to_commit_counts(request_text, changed, asks):
    from code_tools import git_flow

    assert git_flow._asks_not_to_commit(request_text, changed) is asks


@pytest.mark.parametrize("request_text", [
    # What a real request said
    "These take that part for the person's words: the classifier's input, the rule about \"don't commit X\" in git_flow.py, "
    "and the commit agent's `request`. Fix them",
    'A request that says "don\'t commit" is merged. Fix that', "Fix how 'don't commit' is read", "Fix how \u201cdo not commit\u201d is read",
    "Fix how \u2018do not commit\u2019 is read", 'Also match "leave it uncommitted", "without committing" and "no commits".',
    'Fix the parser. "Don\'t commit" is only an example here', 'Handle a request with "write it up,\ndon\'t commit" in it',
    "Rename the case `don't commit` to `held back`", "Fix the case ``do not commit``",
    "test_which_requests[Write it up, don't commit-changed0-True] fails, fix it",
    "tests/test_a.py::TestIt::test_b[no commits please] fails, fix it",
    "Fix this log line:\n\n> You asked for no commits\n> without committing\n\nIt should be shorter",
    "Add this case:\n```python\n(\"Write it up, don't commit\", True)\n```\nand run it", "Add:\n~~~\ndon't commit\n~~~",
    'Add these cases:\n- "don\'t commit"\n- "no commits"',
])
def test_a_request_that_only_quotes_not_to_commit_does_not_ask_it(request_text):
    from code_tools import git_flow

    assert git_flow.ASKS_NOT_TO_COMMIT.search(request_text)
    assert git_flow._asks_not_to_commit(request_text, ["a.py"]) is False


@pytest.mark.parametrize("request_text", [
    # Said outside the quote, before or after it
    'Fix how "don\'t commit" is read, and don\'t commit', "Don't commit. Fix the case `no commits`",
    "> no commits\n\nFix that message, without committing", "```\nno commits\n```\nFix it, don't commit",
    "Fix 'a' and don't commit 'b'", 'Fix "a", don\'t commit, then show "b"', "Fix `a`, don't commit, then show `b`",
    # All of the request is in quotes
    '"Fix the parser, don\'t commit"', "@task 'Fix the parser, don't commit'", "> Fix the parser\n> and don't commit",
    "```\nFix the parser, don't commit\n```", "## Request\n\n\"Fix the parser, don't commit\"",
    # Someone's words passed on as the instruction
    'The owner said: "fix the parser, don\'t commit"', 'Micky asked for this: "fix the parser, no commits"',
    "She wrote:\n\n> Fix the parser, don't commit", "Do this:\n```\nFix the parser, don't commit\n```",
    # Quotation marks that only stress it
    'Fix the parser, "do not commit".', 'Fix the parser but "don\'t commit"', 'Fix the parser. "Don\'t commit!" Then stop',
    'Fix the parser and "do not commit" please',
    # Not surely a quote: inches, an apostrophe, one that isn't closed, a gap between two quotes
    'Make it 5" wide, don\'t commit, and 6" high', "Fix the users' list, don't commit, and the tests' data",
    'Fix "the parser, and don\'t commit', "Fix `the parser, don't commit, and `b`", "Fix it:\n```\ncode\n\nDon't commit",
    'Fix "the parser\n\nDon\'t commit\n\nand the lexer"', "test_a[1] fails, fix it, don't commit [now]",
])
def test_not_to_commit_counts_when_the_request_itself_says_it_or_may(request_text):
    from code_tools import git_flow

    assert git_flow._asks_not_to_commit(request_text, ["a.py"]) is True


@pytest.mark.parametrize("request_text", [
    # A curly apostrophe, which macOS types by itself
    "Fix the parser, don\u2019t commit", "Don\u2019t git commit this", "Fix the parser. DON\u2019T COMMIT.",
    "don\u2019t commit uv.lock or the change",
    "Change nothing else, commit nothing, and don't touch uv.lock", "Fix the parser and commit nothing", "Fix it. Git commit nothing!",
    "Fix it\n- commit nothing yet", "Fix it, but you must commit nothing",
    "Fix the parser, never commit it", "Never commit this.", "Fix it; never commit that, please", "never commit them",
    "Never git commit the change", "Fix it (never commit the changes)", "Fix it and never commit my changes",
    "Never commit your changes until I've read them", "Fix it. Never commit anything", "never commit anything, just show me",
    "Fix it, never commit it because I will", "Fix it. You should never commit it", '"Fix the parser, never commit it"',
    'The owner said: "fix it, commit nothing"', "There's an untracked uv.lock. Fix the parser, never commit it",
])
def test_more_ways_to_ask_for_no_commit(request_text):
    from code_tools import git_flow

    assert git_flow._asks_not_to_commit(request_text, ["a.py"]) is True


@pytest.mark.parametrize("request_text", [
    # Files, as after "don't commit"
    "Fix it, don\u2019t commit uv.lock", "An untracked uv.lock appeared, don\u2019t commit it", "Don\u2019t commit untracked files",
    "Fix it, never commit uv.lock", "Never commit `uv.lock`. Fix it", "Never commit scratch files or images.",
    "never commit untracked files", "never commit the lockfile", "Never commit this file", "never commit that .env",
    "An untracked uv.lock appeared, never commit it", "never commit the change log",
    # A rule about something else
    "The agent must never commit secrets", "Never commit to main directly", "never commit anything secret",
    "Never commit anything to main directly", "never commit anything without running the tests",
    "The agent must never commit it", "Make sure the workers never commit the changes",
    # Something is committed, or it says what another does
    "Commit nothing else", "commit nothing but the docs", "With a clean tree the step should commit nothing",
    # Quoted
    "Fix how \"don\u2019t commit\" is read", "Fix how \u201cdon\u2019t commit\u201d is read", "Fix how \u2018don\u2019t commit\u2019 is read",
    "Fix how 'don\u2019t commit' is read", 'Fix how "commit nothing" is read', "Fix the case `never commit it`",
])
def test_what_is_still_no_request_for_no_commit(request_text):
    from code_tools import git_flow

    assert git_flow._asks_not_to_commit(request_text, ["a.py"]) is False


def test_a_change_whose_request_quotes_not_to_commit_is_merged(repo, tmp_path):
    wt = _worktree(repo, tmp_path)
    report = _steps(repo, wt)('Write down how the rule about "don\'t commit" works',
                              lambda: (wt / "RULE.md").write_text("the rule\n"))
    assert report["merge"].get("merged"), report
    assert _git(repo, "show", "--name-only", "--format=", "HEAD") == "RULE.md"
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("needs_it", [False, True])
def test_an_untracked_file_does_not_hide_that_the_change_breaks_a_main_that_moved(repo, tmp_path, monkeypatch, needs_it):
    """A failing check says the change needs the person's files only when it passes with them on what main is now."""
    wt, base = _started(repo, tmp_path, monkeypatch, snapshot=True)
    # Fails once main's file and the change's are together: always, or only without the person's file
    monkeypatch.setenv("CODE_TEST_COMMAND", "test ! -e main.txt || test ! -e work.txt" + (" || test -e ideas.txt" if needs_it else ""))
    _commit(repo, "main moved", main="main\n")
    before = _checkout(repo)
    report = _steps(repo, wt, base)("Do the work", lambda: _commit(wt, "Add the work", work="work\n"))
    if needs_it:
        assert "Applied the change to your working tree, uncommitted (work.txt)" in report["answer"], report
        return
    assert report["verdict"] == "fix" and "moved since flow was checked" in report["reason"], report
    assert _checkout(repo) == before and _git(repo, "branch", "--list", "flow")


@pytest.mark.parametrize("file, merged", [("work.txt", True), ("uv.lock", False)])
def test_a_file_named_not_to_be_committed_holds_the_change_back_only_when_it_is_in_it(repo, tmp_path, monkeypatch,
                                                                                      file, merged):
    wt, base = _started(repo, tmp_path, monkeypatch, snapshot=True)
    report = _steps(repo, wt, base)("Do the work. Do not commit uv.lock.", lambda: (wt / file).write_text("new\n"))
    assert report["merge"]["merged"] is merged, report
    assert (repo / file).read_text() == "new\n"
    assert bool(_git(repo, "ls-files", file)) is merged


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
