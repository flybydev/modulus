# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for what keeps a merge (merge_flow_branch in modulus/core/git/worktree.py) from losing the person's own work.
"""
import subprocess

import pytest

from modulus.core.git import worktree
from modulus.core.git.worktree import merge_flow_branch
from tests.support.git_repos import commit_texts, git


@pytest.fixture
def branch(repo, tmp_path):
    """A flow's branch with a commit to land, whose worktree is another folder."""
    folder = tmp_path / "flow"
    git(repo, "worktree", "add", "-q", "-b", "modulus/work", str(folder), "HEAD")
    commit_texts(folder, "the work", feature="new\n")
    return "modulus/work"


def test_nothing_is_merged_when_the_uncommitted_edits_cant_be_stashed(repo, branch, monkeypatch):
    run_git = worktree.git

    def no_stash(folder, *args, **options):
        if args[:2] == ("stash", "push"):
            return subprocess.CompletedProcess(args, 1, "", "error: could not write index")
        return run_git(folder, *args, **options)

    monkeypatch.setattr(worktree, "git", no_stash)
    (repo / "notes.txt").write_text("the person's\n")
    before = git(repo, "rev-parse", "HEAD")

    merged, said = merge_flow_branch(str(repo), git(repo, "branch", "--show-current"), branch)

    assert not merged and "Could not stash" in said and "could not write index" in said and f"Kept branch {branch}" in said
    assert git(repo, "rev-parse", "HEAD") == before and git(repo, "rev-parse", "--verify", branch)
    assert (repo / "notes.txt").read_text() == "the person's\n"
