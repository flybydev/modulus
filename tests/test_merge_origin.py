# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""merge_to_origin (detached HEAD, checks on a moved main) and saved permission rules."""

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
    assert "doesn't parse" in result and "unchanged" in result, result
    assert _git(repo, "rev-parse", "HEAD") == before
    assert _git(repo, "branch", "--list", "flow")


def test_saved_program_name_matches_the_path_it_is_invoked_by():
    matches = code("_matches")
    assert matches("scripts/check.sh --fast", "check.sh")
    assert matches("./check.sh", "check.sh")
    assert matches("check.sh", "check.sh")
    assert matches("scripts/check.sh", "scripts/check.sh")
    assert not matches("other/check.sh", "scripts/check.sh")
    assert not matches("scripts/check.sh.bak", "check.sh")
