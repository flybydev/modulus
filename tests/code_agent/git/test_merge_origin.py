# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""merge_to_origin (detached HEAD, checks on a moved main) and saved permission rules."""

import json
import subprocess
import threading
from pathlib import Path

import pytest

from modulus.core.evals.runner import function_runner, load_eval, run_eval
from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.llm.messages import LLMResponse
from tests.code_agent.test_code import code
from tests.support.paths import ROOT
from tests.support.tool_parts import git_flow


class Reader:
    """Stands in for the model that reads whether a request wants its change merged, held or left uncommitted."""

    price = None

    def __init__(self):
        self.says, self.asked = ("merge", []), []

    def get_model(self):
        return "reader"

    def chat(self, messages, system=None, tools=None, timeout=None):
        self.asked.append(json.loads(messages[0].content))
        says = self.says() if callable(self.says) else self.says
        return LLMResponse(text=says if isinstance(says, str) else
                           json.dumps({"change": says[0], "leave_out": says[1]}))


@pytest.fixture
def reader(monkeypatch):
    from code_tools.approvals import permissions

    model = Reader()
    monkeypatch.setattr(permissions, "_get_classifier_llm", lambda: model)
    git_flow._baseline.clear()
    yield model
    git_flow._baseline.clear()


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


@pytest.mark.parametrize("snapshot", [False, True])
@pytest.mark.parametrize("slow_on", ["merged tree", "origin branch"])
def test_a_static_check_that_runs_out_of_time_refuses_the_merge_and_applies_nothing(repo, tmp_path, monkeypatch, snapshot,
                                                                                    slow_on):
    """It isn't a failure, which would mean that the change needs the person's uncommitted files."""
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE

    if snapshot:
        (repo / "ideas.txt").write_text("my notes\n")
        wt = _worktree(repo, tmp_path)
        _commit(wt, SNAPSHOT_MESSAGE, ideas="my notes\n")
        _commit(wt, "the work", b="b\n")
    else:
        wt = _diverge(repo, tmp_path)
    slow = "sleep 60" if slow_on == "merged tree" else "test -e b.txt && echo 'b.py:1:1: F401 unused' && exit 1; sleep 60"
    monkeypatch.setenv("CODE_CHECK_COMMANDS", json.dumps([slow]))
    real, limits = git_flow.run_process, []

    def run(command, folder, seconds, *args, **kwargs):
        if command != slow:
            return real(command, folder, seconds, *args, **kwargs)
        limits.append(seconds)
        # Only the one that sleeps gets a short time: the other must finish, however busy the machine is
        finds = slow_on == "origin branch" and (Path(folder) / "b.txt").exists()
        return real(command, folder, 60 if finds else 0.05, *args, **kwargs)
    monkeypatch.setattr(git_flow, "run_process", run)
    before = _git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain")
    result = _merge(repo, wt)
    assert "didn't finish in 120s, nor in 300s when tried again" in result and "Kept branch flow" in result, result
    assert "says nothing against the change" in result and "uncommitted" not in result, result
    assert limits == ([120, 300] if slow_on == "merged tree" else [120, 120, 300])
    assert (_git(repo, "rev-parse", "HEAD"), _git(repo, "status", "--porcelain")) == before
    assert not (repo / "b.txt").exists() and _git(repo, "show", "flow:b.txt") == "b"


def test_a_test_run_that_could_not_finish_does_not_apply_the_change_uncommitted(repo, tmp_path, monkeypatch):
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE

    (repo / "ideas.txt").write_text("my notes\n")
    wt = _worktree(repo, tmp_path)
    _commit(wt, SNAPSHOT_MESSAGE, ideas="my notes\n")
    _commit(wt, "the work", b="b\n")
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "[]")
    why = "the tests couldn't finish: no test finished for 12 minutes"
    monkeypatch.setattr(git_flow, "_run_tests_in", lambda folder, command, label=None: {
        "command": command, "ok": False, "code": 124, "unfinished": True, "failing": [], "test_count": None,
        "summary": why, "output": why, "stopped_early": True})
    result = _merge(repo, wt)
    assert why in result and "says nothing against the change" in result and "Kept branch flow" in result, result
    assert not (repo / "b.txt").exists() and _git(repo, "show", "flow:b.txt") == "b"


def test_a_static_check_that_finishes_the_second_time_lets_the_merge_go_on(repo, tmp_path, monkeypatch):
    wt = _diverge(repo, tmp_path)
    monkeypatch.setenv("CODE_CHECK_COMMANDS", "true")
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    real, tried = git_flow.run_process, []

    def run(command, folder, seconds, *args, **kwargs):
        tried.append(seconds)
        if len(tried) == 1:
            raise TimeoutError("")
        return real(command, folder, seconds, *args, **kwargs)
    monkeypatch.setattr(git_flow, "run_process", run)
    result = _merge(repo, wt)
    assert result.startswith("Merged flow") and tried[:2] == [120, 300], result
    assert (repo / "b.txt").exists()


def test_fast_forward_skips_the_check(repo, tmp_path):
    from modulus.core.git.worktree import merge_flow_branch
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
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE, merge_flow_branch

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
    from modulus.core.git.worktree import merge_flow_branch
    from modulus.core.resources.agent import Stopped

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
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE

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
    from code_tools.shell.commands import _matches as matches

    assert matches("scripts/check.sh --fast", "check.sh")
    assert matches("./check.sh", "check.sh")
    assert matches("check.sh", "check.sh")
    assert matches("scripts/check.sh", "scripts/check.sh")
    assert not matches("other/check.sh", "scripts/check.sh")
    assert not matches("scripts/check.sh.bak", "check.sh")


def test_a_snapshot_commit_is_never_merged_even_when_no_base_is_given(repo, tmp_path):
    """A home project's code from before snapshots passes no base: the person's untracked files stay uncommitted."""
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE, merge_flow_branch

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


def test_a_commit_main_has_already_leaves_no_empty_one_when_the_branch_is_replayed(repo, tmp_path):
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE, merge_flow_branch

    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    wt, main = _worktree(repo, tmp_path), _git(repo, "branch", "--show-current")
    (repo / "ideas.txt").write_text("my notes\n")
    _commit(wt, SNAPSHOT_MESSAGE, ideas="my notes\n")
    _commit(repo, "Shared work", shared="shared\n")
    _git(wt, "cherry-pick", main)
    _git(wt, "commit", "-q", "--allow-empty", "-m", "Empty already")
    (wt / "own.txt").write_text("own\n")
    _git(wt, "add", "own.txt")
    _git(wt, "-c", "user.name=Ann", "-c", "user.email=ann@a", "commit", "-qm", "Own work\n\nWhy.")
    before, checked = _git(repo, "rev-parse", "HEAD"), []

    def verify(folder, changed):
        checked.append((_git(folder, "rev-parse", "HEAD^1"), changed, _git(folder, "ls-files", "*.txt").split()))
    ok, said = merge_flow_branch(str(repo), main, "flow", worktree=str(wt), verify=verify)
    assert ok and said.startswith("Merged flow"), said
    assert _git(repo, "log", "--format=%an %B", f"{before}..HEAD") == "Ann Own work\n\nWhy."
    assert _git(repo, "rev-parse", "HEAD^") == before and _git(repo, "status", "--porcelain") == "?? ideas.txt"
    assert checked == [(before, ["own.txt"], ["own.txt", "shared.txt"])]
    # With nothing of its own it's still said to be there already, and adds no commit
    before = _git(repo, "rev-parse", "HEAD")
    _git(wt, "checkout", "-q", "-b", "again", _git(wt, "log", "--format=%H", "--grep=Shared work"))
    ok, said = merge_flow_branch(str(repo), main, "again", worktree=str(wt), verify=verify)
    assert ok and "already on" in said and "nothing left to merge" in said, said
    assert _git(repo, "rev-parse", "HEAD") == before and len(checked) == 1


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


# A plain order, and one that only the model reads as such
@pytest.mark.parametrize("asked", ["do not commit", "never commit it"])
def test_a_request_that_says_not_to_commit_leaves_its_change_uncommitted(repo, tmp_path, reader, asked):
    reader.says = "uncommitted", []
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
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE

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


# Every pair of the three, not all eight combinations
@pytest.mark.parametrize("snapshot, conflict, left_over", [
    (False, False, False), (False, True, True), (True, False, True), (True, True, False)])
def test_the_flow_lands_only_the_branchs_work_when_it_merged_main(repo, tmp_path, monkeypatch, snapshot, conflict,
                                                                  left_over):
    """`left_over`: the run stopped before the merge of main was committed, so its worktree's closing did that."""
    from modulus.core.git.worktree import LEFTOVER_MESSAGE, _commit_leftovers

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
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE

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
    from modulus.core.git.worktree import SNAPSHOT_MESSAGE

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


def test_where_a_change_stays_goes_by_the_model_and_a_plain_order(reader):
    yes, no, hold, silent = ("uncommitted", []), ("merge", []), ("hold", []), "I can't say"
    lock = "merge", ["uv.lock"]
    cases = [
        # request, changed files, what the model says, where the change stays ("": it's merged), whether that's clear
        ("Fix it, don't commit", ["a.py"], yes, "tree", True), ("Fix it. Do not commit.", ["a.py"], yes, "tree", True),
        ("Fix it, don\u2019t commit", ["a.py"], yes, "tree", True), ("Leave it uncommitted", ["a.py"], yes, "tree", True),
        ("Fix it without committing", ["a.py"], yes, "tree", True),
        ("Write a.py with your analysis (don\u2019t commit, no need to run tests)", ["a.py"], yes, "tree", True),
        ("Write a.py with your analysis (commit nothing, no need to run tests)", ["a.py"], yes, "tree", False),
        ("Fix it and commit it", ["a.py"], no, "", True), ("Write a shorter commit message", ["a.py"], no, "", True),
        ('Fix how "don\'t commit" is read', ["a.py"], no, "", True),
        # The files it names count when they're in the change
        ("Fix it. Don't commit uv.lock", ["a.py"], lock, "", True), ("Never commit uv.lock", ["a.py"], lock, "", True),
        ("Do not commit uv.lock", ["sub/uv.lock"], lock, "tree", True), ("Never commit `uv.lock`", ["uv.lock"], lock, "tree", True),
        ("Don't commit build/", ["build/out.js"], ("merge", ["build/"]), "tree", True),
        ("Don't commit pkg/uv.lock", ["uv.lock"], ("merge", ["pkg/uv.lock"]), "", True),
        ("Don't commit uv.lock or the change", ["a.py"], ("uncommitted", ["uv.lock"]), "tree", True),
        # Asked to hold it, in words no pattern knows
        ("Fix the parser. I want to look before it goes into main", ["a.py"], hold, "branch", False),
        ("Fix it, leave it on its branch", ["a.py"], hold, "branch", False), ("Fix it, don't commit", ["b.py"], hold, "branch", False),
        ("Fix the merge queue", ["a.py"], no, "", True), ("Fix the parser", ["a.py"], no, "", True),
        # They disagree, or there's no answer: never merged
        ("Never commit it", ["a.py"], yes, "tree", False), ("Explain why we don't commit logs", ["a.py"], no, "branch", False),
        ("Fix it, do not commit it", ["a.py"], silent, "tree", False), ("Fix it, then commit", ["a.py"], silent, "branch", False),
        ("Fix it. Don't merge", ["a.py"], silent, "branch", False), ("Rename it", ["a.py"], silent, "", True),
        ("Rename that", ["a.py"], '{"change": "yes", "leave_out": []}', "", True),
        ("Commit it. " + "x" * 20_000, ["a.py"], no, "branch", False),
    ]
    wrong = []
    for request, changed, reader.says, where, clear in cases:
        got, why = git_flow._stays_uncommitted(request, changed)
        if (got, not why) != (where, clear):
            wrong.append((request[:50], got, why))
    assert not wrong, wrong
    assert reader.asked[0] == {"request": "Fix it, don't commit", "changed_files": ["a.py"], "earlier_work": False}
    assert len(reader.asked) == len(cases) - 1              # not about the one that's too long

    # No request, or only "merge it" about earlier work: no question
    for request in ("", f"merge it\n\n{git_flow.EARLIER_REQUEST}\n\nFix it and commit"):
        assert git_flow._stays_uncommitted(request, ["a.py"]) == ("", "")
    assert len(reader.asked) == len(cases) - 1


def test_a_change_that_may_be_meant_to_stay_uncommitted_waits_on_its_branch_for_merge_it(repo, tmp_path, monkeypatch, reader):
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    wt = _worktree(repo, tmp_path)
    head, run = _git(repo, "rev-parse", "HEAD"), _steps(repo, wt)
    report = run("Explain in why.py why we don't commit logs", lambda: (wt / "why.py").write_text("# size\n"))
    assert report["verdict"] == "nothing" and report["merge"]["branch"] == "flow", report
    assert "a model read it as not meaning this change" in report["answer"] and 'send "merge it"' in report["answer"]
    assert _git(repo, "rev-parse", "HEAD") == head and _git(repo, "status", "--porcelain") == ""
    assert len(reader.asked) == 1                           # the check and the merge go by one answer
    assert run("merge it")["verdict"] == "merged"
    assert (repo / "why.py").exists() and len(reader.asked) == 1


def test_work_that_waits_for_merge_it_is_not_merged_with_the_next_change(repo, tmp_path, monkeypatch, reader):
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    wt = _worktree(repo, tmp_path)
    head, run = _git(repo, "rev-parse", "HEAD"), _steps(repo, wt)
    run("Fix it, do not commit it", lambda: (wt / "first.py").write_text("# 1\n"))
    for request, name in (("Now add a docstring", "second.py"), ("Add a third and commit it", "third.py")):
        report = run(request, lambda name=name: (wt / name).write_text("# more\n"))
        assert report["merge"]["branch"] == "flow" and _git(repo, "rev-parse", "HEAD") == head, report
        assert report["answer"].count("work of an earlier request") == 1 and 'send "merge it"' in report["answer"]
    assert run("merge it")["verdict"] == "merged"
    assert all((repo / name).exists() for name in ("first.py", "second.py", "third.py"))
    assert "modulusheld" not in _git(repo, "config", "--list")


def test_the_model_is_asked_again_about_a_file_added_after_the_check(reader):
    request = "Fix it. Don't commit the lockfile"
    reader.says = lambda: ("merge", ["uv.lock" if "uv.lock" in reader.asked[-1]["changed_files"] else "the lockfile"])
    assert git_flow._stays_uncommitted(request, ["a.py", "b.py"]) == ("", "")
    assert git_flow._stays_uncommitted(request, ["a.py"]) == ("", "") and len(reader.asked) == 1
    assert git_flow._stays_uncommitted(request, ["a.py", "uv.lock"]) == ("tree", "") and len(reader.asked) == 2


def test_a_request_does_not_wait_long_for_a_model_that_does_not_answer(repo, tmp_path, monkeypatch, reader):
    monkeypatch.setattr(git_flow, "UNCOMMITTED_TIMEOUT", 0.05)
    answer = threading.Event()
    reader.says = lambda: answer.wait(30) and ""
    wt = _worktree(repo, tmp_path)
    try:
        report = _steps(repo, wt)("Write IDEAS.md, don't commit", lambda: (wt / "IDEAS.md").write_text("ideas\n"))
    finally:
        answer.set()
    assert "no answer within 0.05 seconds" in report["answer"] and (repo / "IDEAS.md").exists(), report
    # What it says to run commits the change
    command = report["answer"].split("To commit it, run `")[1].split("`")[0]
    subprocess.run(f"{command} -qm ideas", shell=True, check=True)
    assert _git(repo, "show", "--name-only", "--format=", "HEAD") == "IDEAS.md"


def test_the_eval_runs_and_a_model_that_reads_every_request_right_passes_it(reader, monkeypatch):
    root = ROOT
    spec = load_eval(root / "evals" / "uncommitted.toml")
    asks = {json.loads(case.input)["request"]: case.expect_decision == "ask" for case in spec.cases}
    assert len(asks) == len(spec.cases)
    # No case that's merged has a uv.lock in its change
    reader.says = lambda: ("hold" if asks[reader.asked[-1]["request"]] else "merge", ["uv.lock"])
    monkeypatch.chdir(root / "modulus/templates/home")
    result = run_eval(spec, function_runner(spec.deployment))
    assert result["bar"]["met"] and result["summary"]["passed"] == len(spec.cases) == len(reader.asked), result["results"]


def test_a_change_whose_request_quotes_not_to_commit_is_merged(repo, tmp_path, reader):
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
def test_a_file_named_not_to_be_committed_holds_the_change_back_only_when_it_is_in_it(repo, tmp_path, monkeypatch, reader,
                                                                                      file, merged):
    reader.says = "merge", ["uv.lock"]
    wt, base = _started(repo, tmp_path, monkeypatch, snapshot=True)
    report = _steps(repo, wt, base)("Do the work. Do not commit uv.lock.", lambda: (wt / file).write_text("new\n"))
    assert report["merge"]["merged"] is merged, report
    assert (repo / file).read_text() == "new\n"
    assert bool(_git(repo, "ls-files", file)) is merged


def _earlier_work(repo, tmp_path):
    """A worktree with an earlier request's work, left unmerged on its branch."""
    wt = _worktree(repo, tmp_path)
    (wt / "earlier.txt").write_text("from an earlier request\n")
    _git(wt, "add", "-A")
    _git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "earlier work")
    return wt


def test_a_change_asked_to_be_held_without_the_word_commit_stays_on_its_branch(repo, tmp_path, monkeypatch, reader):
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    reader.says = "hold", []
    wt = _worktree(repo, tmp_path)
    head, run = _git(repo, "rev-parse", "HEAD"), _steps(repo, wt)
    report = run("Add notes.py, I want to look before it goes into main", lambda: (wt / "notes.py").write_text("# 1\n"))
    assert report["verdict"] == "nothing" and report["merge"]["branch"] == "flow", report
    assert "asking not to merge this change yet. To have it merged, send \"merge it\"" in report["answer"]
    assert _git(repo, "rev-parse", "HEAD") == head and _git(repo, "status", "--porcelain") == ""
    assert run("merge it")["verdict"] == "merged" and (repo / "notes.py").exists()


def test_only_a_request_to_merge_lets_earlier_work_in(repo, tmp_path, monkeypatch, reader):
    monkeypatch.setenv("CODE_TEST_COMMAND", "true")
    wt = _earlier_work(repo, tmp_path)
    head, run = _git(repo, "rev-parse", "HEAD"), _steps(repo, wt)
    cases = [
        # request, what the model says, what the answer adds to where the work is
        ("Why did the merge fail?", ("hold", []), ""),
        ("Don't merge that yet, just explain the diff", ("hold", []), ""),
        ("Leave that uncommitted, no merge", ("uncommitted", []), "asking not to commit"),
        # The model is wrong, or gives no answer: the plain order counts, and so does the doubt
        ("Don't commit or merge that", ("merge", []), "seems to say not to commit"),
        ("Can you merge the thing?", "I can't say", "no model could tell"),
        ("What does calc.py do?", "I can't say", ""),
    ]
    for request, reader.says, why in cases:
        report = run(request)
        assert report["verdict"] == "nothing" and _git(repo, "rev-parse", "HEAD") == head, (request, report)
        assert "Earlier unmerged work is still on flow" in report["answer"] and 'say "merge it"' in report["answer"], report
        assert why in report["answer"] and (why or "no model" not in report["answer"]), (request, report)
    assert reader.asked[0] == {"request": cases[0][0], "changed_files": ["earlier.txt"], "earlier_work": True}
    # Not the person's words: no question about them
    asked, reader.says = len(reader.asked), ("merge", [])
    for request in ("[automatic] The worker is done: merge its work", "[from session ab12] merge that please"):
        assert run(request)["verdict"] == "nothing" and len(reader.asked) == asked, request
    assert _git(repo, "rev-parse", "HEAD") == head

    report = run("Looks good to me, you can land that")
    assert report["verdict"] == "merged" and (repo / "earlier.txt").exists(), report
    assert len(reader.asked) == asked + 1


def test_a_test_that_scripts_no_model_asks_none(repo, tmp_path):
    wt = _worktree(repo, tmp_path)
    report = _steps(repo, wt)("Write IDEAS.md, don't merge", lambda: (wt / "IDEAS.md").write_text("ideas\n"))
    assert "no model could tell whether the change may be merged (none is set up)" in report["answer"], report


def test_earlier_unmerged_work_waits_until_asked_for(repo, tmp_path, reader):
    reader.says = "hold", []
    wt = _earlier_work(repo, tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    run = _steps(repo, wt)
    report = run("What does calc.py do?")                            # changes nothing itself
    assert report["verdict"] == "nothing" and "Earlier unmerged work is still on flow" in report["answer"], report
    assert _git(repo, "rev-parse", "HEAD") == head
    assert run("merge it")["verdict"] == "merged"
    assert (repo / "earlier.txt").exists()
