# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for running git in a folder (modulus/core/git/run.py)."""

import subprocess

import pytest

from modulus.core.git.run import git, git_bytes
from modulus.core.git.worktree import _git_until_stopped


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    assert git(folder, "init", "-q").returncode == 0
    return folder


def test_it_runs_in_the_folder_and_a_failure_is_the_callers_to_look_at(repo, tmp_path):
    assert git(repo, "rev-parse", "--is-inside-work-tree").stdout == "true\n"
    failed = git(tmp_path / "missing", "status")
    assert failed.returncode != 0 and "missing" in failed.stderr


def test_env_is_added_to_the_environment(repo, monkeypatch):
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Ann")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "ann@old")
    for run in (git, git_bytes):
        said = run(repo, "var", "GIT_AUTHOR_IDENT", env={"GIT_AUTHOR_EMAIL": "ann@new"}).stdout
        assert (said if isinstance(said, str) else said.decode()).startswith("Ann <ann@new>")


def test_text_that_is_not_utf8_comes_back_whole_or_fit_to_show_and_bytes_untouched(repo):
    content = b"caf\xe9\r\n"
    blob = git_bytes(repo, "hash-object", "-w", "--stdin", input=content).stdout.decode().strip()
    assert git_bytes(repo, "cat-file", "blob", blob).stdout == content
    assert git(repo, "cat-file", "blob", blob).stdout == "caf\udce9\n"
    assert git(repo, "cat-file", "blob", blob, errors="replace").stdout == "caf\ufffd\n"


def test_a_merge_that_can_be_stopped_reads_what_git_says_the_same_way(repo):
    """A hook may print anything."""
    blob = git_bytes(repo, "hash-object", "-w", "--stdin", input=b"caf\xe9\n").stdout.decode().strip()
    for stopped in (None, lambda: False):
        assert _git_until_stopped(str(repo), "cat-file", "blob", blob, stopped=stopped).stdout == "caf\udce9\n"


def test_it_ends_git_after_the_timeout(repo):
    for run in (git, git_bytes):
        with pytest.raises(subprocess.TimeoutExpired):
            run(repo, "-c", "alias.wait=!sleep 5", "wait", timeout=0.2)
