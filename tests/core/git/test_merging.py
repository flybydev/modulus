# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for what keeps a merge (merge_flow_branch in modulus/core/git/merging.py) from landing what it shouldn't, and from
losing the person's own work or the branch's.
"""
import subprocess
from pathlib import Path

import pytest

from modulus.core.git import merging
from modulus.core.git.branches import CheckUnfinished
from modulus.core.git.merging import merge_flow_branch
from modulus.core.git.worktree import snapshot_working_tree
from modulus.core.resources.agent import Stopped
from tests.support.git_repos import commit_texts, git

BRANCH = "modulus/work"


class Checkout:
    """The person's checkout, with a file of theirs that isn't committed, and a flow's branch with a commit to land."""

    def __init__(self, repo, folder):
        self.repo, self.folder = repo, folder
        self.main = git(repo, "branch", "--show-current")

    def start(self, on="HEAD"):
        git(self.repo, "worktree", "add", "-q", "-b", BRANCH, str(self.folder), on)
        commit_texts(self.folder, "the work", feature="new\n")

    def edit(self):
        (self.repo / "notes.txt").write_text("the person's\n")

    def merge(self, into=None, **options):
        return merge_flow_branch(str(self.repo), into or self.main, BRANCH, worktree=str(self.folder), **options)

    def state(self):
        """What a merge that doesn't land leaves as it was: main, the branch, the files and the stash."""
        return [git(self.repo, *args) for args in (("rev-parse", "HEAD", BRANCH), ("status", "--porcelain"), ("stash", "list"))]


@pytest.fixture
def checkout(repo, tmp_path):
    return Checkout(repo, tmp_path / "flow")


def _git_failing(monkeypatch, *failing):
    """Git as it is, except that the command starting with these words fails."""
    run_git = merging.git

    def run(folder, *args, **options):
        if args[:len(failing)] == failing:
            return subprocess.CompletedProcess(args, 1, "", "error: no space left")
        return run_git(folder, *args, **options)
    monkeypatch.setattr(merging, "git", run)


def _hook(repo, command):
    """A hook of the person's that refuses each merge commit, after `command`."""
    hook = repo / ".git" / "hooks" / "pre-merge-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n{command}\nexit 1\n")
    hook.chmod(0o755)


def _raising(error):
    def check(folder, changed):
        raise error
    return check


def _broken(folder, changed):
    return "a test fails"


@pytest.mark.parametrize("options, said", [
    ({"into": "release"}, "is on '{main}', not 'release'"),
    ({"verify_rest": _broken}, "merged into {main} fails: a test fails"),
    ({"verify_rest": _raising(CheckUnfinished("too slow"))}, "came to no result, which says nothing against the change: too slow"),
    ({"verify_rest": _raising(OSError("no disk"))}, "the check of the merged result couldn't run: no disk"),
], ids=["another branch is checked out", "the check fails", "the check doesn't finish", "the check breaks"])
def test_a_merge_that_is_refused_changes_nothing(checkout, options, said):
    checkout.start()
    before = checkout.state()
    merged, why = checkout.merge(**options)
    assert not merged and said.format(main=checkout.main) in why and f"Kept branch {BRANCH}" in why
    assert "moved since" not in why
    assert checkout.state() == before


@pytest.mark.parametrize("needs_the_persons_files", [False, True])
def test_a_change_no_worktree_can_be_made_to_check_is_refused(checkout, monkeypatch, needs_the_persons_files):
    base = None
    if needs_the_persons_files:
        checkout.edit()
        base = snapshot_working_tree(str(checkout.repo))
    checkout.start(on=base or "HEAD")
    before = checkout.state()
    _git_failing(monkeypatch, "worktree", "add")
    merged, why = checkout.merge(base=base, verify_rest=lambda folder, changed: None)
    assert not merged and "couldn't make a worktree to check it in: error: no space left" in why
    assert checkout.state() == before


@pytest.mark.parametrize("moved, said", [(False, "with your uncommitted files (it needs them"),
                                         (True, "with your uncommitted files and without them: a test fails")])
def test_a_change_that_fails_with_the_persons_files_too_isnt_applied_to_them(checkout, moved, said):
    checkout.edit()
    base = snapshot_working_tree(str(checkout.repo))
    checkout.start(on=base)
    if moved:
        commit_texts(checkout.repo, "meanwhile", other="other\n")
    before = checkout.state()
    merged, why = checkout.merge(base=base, verify=_broken, verify_rest=_broken)
    assert not merged and said in why
    assert checkout.state() == before


def test_a_change_that_only_passes_with_the_persons_files_is_applied_uncommitted(checkout):
    checkout.edit()
    base = snapshot_working_tree(str(checkout.repo))
    checkout.start(on=base)
    head = git(checkout.repo, "rev-parse", "HEAD")
    applied, said = checkout.merge(
        base=base, verify=lambda folder, changed: None if (Path(folder) / "notes.txt").exists() else "no notes")
    assert applied and "uncommitted (feature.txt)" in said and "no notes" in said
    assert git(checkout.repo, "rev-parse", "HEAD") == head
    assert git(checkout.repo, "status", "--porcelain") == "?? feature.txt\n?? notes.txt"


def test_the_snapshot_of_the_persons_files_a_branch_started_from_doesnt_land_with_it(checkout):
    checkout.edit()
    checkout.start(on=snapshot_working_tree(str(checkout.repo)))
    merged, said = checkout.merge()
    assert merged, said
    assert git(checkout.repo, "ls-files", "feature.txt", "notes.txt") == "feature.txt"
    assert git(checkout.repo, "status", "--porcelain") == "?? notes.txt"


@pytest.mark.parametrize("edited, hook", [(False, None), (True, None), (True, "echo hook > notes.txt"),
                                          (True, "echo hook >> feature.txt")])
def test_a_merge_git_or_a_hook_refuses_ends_with_the_checkout_as_it_was(checkout, edited, hook):
    checkout.start()
    commit_texts(checkout.repo, "meanwhile", **{"other" if hook else "feature": "another\n"})
    if edited:
        checkout.edit()
    if hook:
        _hook(checkout.repo, hook)
    before = checkout.state()
    merged, why = checkout.merge()
    assert not merged and "Merge conflict" in why and f"kept branch {BRANCH}" in why
    assert checkout.state() == before
    assert not (checkout.repo / ".git" / "MERGE_HEAD").exists()
    assert not edited or (checkout.repo / "notes.txt").read_text() == "the person's\n"


def test_edits_that_cant_be_put_back_after_a_failed_merge_are_said_to_be_in_the_stash(checkout, monkeypatch):
    checkout.start()
    checkout.edit()
    commit_texts(checkout.repo, "meanwhile", feature="another\n")
    _git_failing(monkeypatch, "stash", "pop")
    merged, why = checkout.merge()
    # As the merge step takes it: the person's to settle, not the lead's
    assert not merged and why.startswith("Uncommitted changes in") and "stash@{0}" in why and "CONFLICT" in why


@pytest.mark.parametrize("name, moved, lands", [("notes", False, True), ("notes", True, False), ("feature", False, False)])
def test_a_version_of_a_file_that_is_only_staged_outlives_the_merge(checkout, name, moved, lands):
    checkout.start()
    if moved:
        commit_texts(checkout.repo, "meanwhile", feature="another\n")
    path = checkout.repo / f"{name}.txt"
    path.write_text("staged\n")
    git(checkout.repo, "add", path.name)
    path.write_text("on disk\n")
    assert checkout.merge()[0] is lands
    assert git(checkout.repo, "show", f":{path.name}") == "staged" and path.read_text() == "on disk\n"
    assert git(checkout.repo, "status", "--porcelain") == f"AM {path.name}" and not git(checkout.repo, "stash", "list")


def test_a_branch_main_was_merged_into_that_conflicts_with_it_since_is_refused_before_the_checkout_is_touched(checkout):
    checkout.start()
    commit_texts(checkout.repo, "meanwhile", other="other\n")
    git(checkout.folder, "merge", "-q", "--no-edit", checkout.main)
    commit_texts(checkout.repo, "since", feature="another\n")
    before = checkout.state()
    merged, why = checkout.merge()
    assert not merged and "Merge conflict" in why and "Aborted merge" not in why
    assert checkout.state() == before


@pytest.mark.parametrize("git_merged", [False, True])
def test_a_merge_stopped_before_it_has_landed_leaves_nothing_of_it(checkout, git_merged):
    checkout.start()
    before = checkout.state()
    with pytest.raises(Stopped):
        checkout.merge(stopped=lambda: not git_merged or (checkout.repo / "feature.txt").exists())
    assert checkout.state() == before


def test_a_commit_made_while_the_branch_was_merged_keeps_the_branch(checkout):
    checkout.start()
    late = []
    assert checkout.merge(on_landed=lambda landed: late.append(commit_texts(checkout.folder, "late", late="late\n")))[0]
    assert git(checkout.repo, "rev-parse", BRANCH) == late[0]


def test_nothing_is_merged_when_the_uncommitted_edits_cant_be_stashed(checkout, monkeypatch):
    checkout.start()
    checkout.edit()
    before = checkout.state()
    _git_failing(monkeypatch, "stash", "push")
    merged, why = checkout.merge()
    assert not merged and "Could not stash" in why and "no space left" in why and f"Kept branch {BRANCH}" in why
    assert checkout.state() == before


def test_untracked_files_are_all_back_when_one_of_them_is_in_the_way_of_the_change(checkout):
    checkout.start()
    checkout.edit()
    (checkout.repo / "feature.txt").write_text("the person's too\n")
    before = checkout.state()
    merged, why = checkout.merge()
    assert not merged and "Restored your working tree" in why
    assert checkout.state() == before
    assert (checkout.repo / "feature.txt").read_text() == "the person's too\n"
    assert (checkout.repo / "notes.txt").read_text() == "the person's\n"
