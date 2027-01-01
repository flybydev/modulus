# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tests for what the start of a flow clears of earlier ones (tidy_flow_branches in modulus/core/git/tidying.py): worktrees and
branches go once their work is proved to be on the origin branch, and anything else stays.
"""
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from modulus.core.git import flow_worktree, tidying, worktree
from modulus.core.git.branches import already_on
from modulus.core.git.flow_worktree import current_flow_worktree, open_flow_worktree
from modulus.core.git.merge_queue import QueuedMerge
from modulus.core.git.merging import merge_flow_branch
from modulus.core.git.tidying import IDLE_WORKTREE_SECONDS, tidy_flow_branches, wait_for_tidying
from modulus.core.git.worktree import snapshot_working_tree
from modulus.core.resources.agent import WORKSPACE_OVERRIDE
from modulus.core.runs import RunStore
from modulus.core.state.machine_lock import machine_store
from tests.support.git_repos import commit_texts, git

LINES = [f"line {n}\n" for n in range(1, 21)]


def _with(**changes):
    """The shared file with some lines changed: _with(l3="new")."""
    return "".join(f"{changes[f'l{n}']}\n" if f"l{n}" in changes else line for n, line in enumerate(LINES, 1))


@pytest.fixture(autouse=True)
def time_enough(monkeypatch):
    """On a busy machine git can take longer than tidying has, and what should go would wait for the next flow."""
    monkeypatch.setattr(tidying, "TIDY_SECONDS", 3600.0)


@pytest.fixture
def origin(repo):
    commit_texts(repo, "shared file", shared="".join(LINES))
    return repo


@pytest.fixture
def flow(origin, tmp_path):
    """Make a flow's branch and worktree as open_flow_worktree does: flow("0000000a", snapshot=True)."""
    def make(digits, snapshot=False):
        path = tmp_path / f"modulus-flow-coding-{digits}"
        start = snapshot_working_tree(str(origin)) if snapshot else "HEAD"
        git(origin, "worktree", "add", "-q", "-b", f"modulus/coding-{digits}", str(path), start)
        return path
    return make


def _main(repo):
    return git(repo, "symbolic-ref", "--short", "HEAD")


def _squash(repo, *commits):
    """Land commits as one new commit on the origin branch, as a merge by another way does."""
    git(repo, "cherry-pick", "--no-commit", *commits)
    git(repo, "commit", "-qm", "Landed under another name")


def _branches(repo):
    return set(git(repo, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads/modulus").split())


def _drop_folder(repo, path):
    git(repo, "worktree", "remove", "--force", str(path))


def _tidy(repo, store=None):
    return tidy_flow_branches(str(repo), _main(repo), store)


def _age(path):
    """Make a worktree look untouched for longer than IDLE_WORKTREE_SECONDS."""
    old = time.time() - IDLE_WORKTREE_SECONDS - 60
    git_dir = Path(git(path, "rev-parse", "--absolute-git-dir"))
    for place in [*path.rglob("*"), path, *(git_dir / n for n in ("HEAD", "index", "logs/HEAD"))]:
        if place.exists():
            os.utime(place, (old, old))


def _mark(path):
    """A flow used this worktree, and its process has let go of it."""
    held = worktree.hold_worktree(str(path))
    assert held is not None
    held.close()


# ---------- branches ----------

def test_a_branch_that_landed_squashed_goes(origin, flow):
    path = flow("0000000a")
    one, two = commit_texts(path, "one", new="1\n"), commit_texts(path, "two", shared=_with(l3="work"))
    _squash(origin, one, two)
    _drop_folder(origin, path)
    assert _tidy(origin) == ["modulus/coding-0000000a"] and _branches(origin) == set()


def test_a_branch_that_landed_replayed_without_its_snapshot_goes(origin, flow):
    (origin / "ideas.txt").write_text("the person's\n")
    path = flow("0000000a", snapshot=True)
    _squash(origin, commit_texts(path, "work", new="1\n"))
    _drop_folder(origin, path)
    assert _tidy(origin) == ["modulus/coding-0000000a"]
    assert (origin / "ideas.txt").read_text() == "the person's\n"


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_branch_that_landed_after_main_was_merged_into_it_goes(origin, flow, snapshot):
    if snapshot:
        (origin / "ideas.txt").write_text("the person's\n")
    path = flow("0000000a", snapshot=snapshot)
    work = commit_texts(path, "work", shared=_with(l3="work"))
    commit_texts(origin, "main moved", main="1\n", shared=_with(l18="main"))
    git(path, "merge", "-q", "--no-edit", _main(origin))
    _squash(origin, work)
    commit_texts(origin, "main moved again", main="2\n")
    _drop_folder(origin, path)
    assert _tidy(origin) == ["modulus/coding-0000000a"]


def test_a_branch_that_landed_goes_when_main_changed_the_same_files_since(origin, flow):
    path = flow("0000000a")
    _squash(origin, commit_texts(path, "work", shared=_with(l3="work")))
    commit_texts(origin, "another part of the file", shared=_with(l3="work", l18="main"))
    _drop_folder(origin, path)
    assert _tidy(origin) == ["modulus/coding-0000000a"]


@pytest.mark.parametrize("commits", [1, 2])
def test_a_branch_that_landed_goes_when_main_rewrote_the_same_lines_since(origin, flow, commits):
    """The work is in main's history, at the commits that landed it."""
    path = flow("0000000a")
    work = [commit_texts(path, "work", shared=_with(l3="work"))]
    if commits == 2:
        work.append(commit_texts(path, "more", new="1\n"))
    for commit in work:
        _squash(origin, commit)
    commit_texts(origin, "rewrite", shared=_with(l3="rewritten"))
    _drop_folder(origin, path)
    assert _tidy(origin) == ["modulus/coding-0000000a"]


def test_work_that_was_on_main_only_before_a_reset_is_kept(origin, flow):
    path = flow("0000000a")
    _squash(origin, commit_texts(path, "work", new="1\n"))
    git(origin, "reset", "-q", "--hard", "HEAD^")
    commit_texts(origin, "another way", new="2\n")
    _drop_folder(origin, path)
    assert _tidy(origin) == []


def test_a_branch_that_did_not_land_is_kept_also_under_a_landed_ones_subject(origin, flow):
    path = flow("0000000a")
    commit_texts(path, "Add the thing", new="1\n")
    commit_texts(origin, "Add the thing", other="1\n")
    _drop_folder(origin, path)
    assert _tidy(origin) == [] and _tidy(origin) == []


def test_a_branch_that_landed_by_half_is_kept(origin, flow):
    path = flow("0000000a")
    one = commit_texts(path, "one", new="1\n")
    commit_texts(path, "two", other="2\n")
    _squash(origin, one)
    _drop_folder(origin, path)
    assert _tidy(origin) == []


def test_work_the_branch_itself_took_back_is_kept(origin, flow):
    path = flow("0000000a")
    commit_texts(path, "an attempt", new="1\n")
    commit_texts(path, "take it back", new=None)
    _drop_folder(origin, path)
    assert _tidy(origin) == []


@pytest.mark.parametrize("committed", [True, False])
def test_work_that_undoes_the_persons_own_change_has_not_landed(origin, flow, committed):
    """Main is as the work wants it, or as the snapshot has it: neither says the person's file was changed back."""
    (origin / "shared.txt").write_text(_with(l3="the person's"))
    path = flow("0000000a", snapshot=True)
    snapshot = git(path, "rev-parse", "HEAD")
    tip = commit_texts(path, "undo it", shared="".join(LINES))
    if committed:
        git(origin, "commit", "-qam", "my change")
    _drop_folder(origin, path)
    assert not already_on(origin, _main(origin), tip, snapshot)
    assert _tidy(origin) == []


def test_work_in_a_file_the_person_had_changed_goes_once_it_landed_without_their_change(origin, flow):
    (origin / "shared.txt").write_text(_with(l18="the person's"))
    path = flow("0000000a", snapshot=True)
    commit_texts(path, "work", shared=_with(l3="work", l18="the person's"))
    commit_texts(origin, "landed", shared=_with(l3="work"))
    commit_texts(origin, "rewrite", shared=_with(l3="rewritten", l18="their change, reworked"))
    _drop_folder(origin, path)
    assert _tidy(origin) == ["modulus/coding-0000000a"]


@pytest.mark.parametrize("driver", ["ours", "union"])
def test_a_merge_driver_does_not_make_work_look_landed(origin, flow, driver):
    git(origin, "config", "merge.ours.driver", "true")
    (origin / ".gitattributes").write_text(f"*.txt merge={driver}\n")
    git(origin, "add", ".gitattributes")
    git(origin, "commit", "-qm", "attributes")
    path = flow("0000000a")
    commit_texts(path, "drop a line", shared="".join(LINES[:2] + LINES[3:]))
    commit_texts(origin, "change it", shared=_with(l3="main"))
    _drop_folder(origin, path)
    assert _tidy(origin) == []


def test_a_snapshot_with_no_work_on_it_goes_once_idle_and_not_before(origin, flow, monkeypatch):
    (origin / "ideas.txt").write_text("the person's\n")
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{int(time.time()) - IDLE_WORKTREE_SECONDS - 60} +0000")
    idle = flow("0000000a", snapshot=True)
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    fresh = flow("0000000b", snapshot=True)
    _drop_folder(origin, fresh)
    assert _tidy(origin) == []                  # a worktree still uses the idle one
    _drop_folder(origin, idle)
    assert _tidy(origin) == ["modulus/coding-0000000a"] and _branches(origin) == {"modulus/coding-0000000b"}


def test_an_idle_snapshot_is_kept_while_no_branch_is_checked_out(origin, flow, monkeypatch):
    (origin / "ideas.txt").write_text("the person's\n")
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{int(time.time()) - IDLE_WORKTREE_SECONDS - 60} +0000")
    _drop_folder(origin, flow("0000000a", snapshot=True))
    main = _main(origin)
    git(origin, "checkout", "-q", "--detach")
    assert tidy_flow_branches(str(origin), "HEAD") == []
    assert tidy_flow_branches(str(origin), main) == ["modulus/coding-0000000a"]


def test_a_snapshot_an_agent_amended_is_work(origin, flow, monkeypatch):
    (origin / "ideas.txt").write_text("the person's\n")
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{int(time.time()) - IDLE_WORKTREE_SECONDS - 60} +0000")
    path = flow("0000000a", snapshot=True)
    (path / "new.txt").write_text("work\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "--amend", "--no-edit")
    _drop_folder(origin, path)
    assert git(origin, "log", "-1", "--format=%s", "modulus/coding-0000000a") == worktree.SNAPSHOT_MESSAGE
    assert _tidy(origin) == []


@pytest.mark.parametrize("where", ["project", "home"])
def test_a_snapshot_a_stopped_run_can_go_on_from_is_kept(origin, flow, tmp_path, monkeypatch, where):
    (origin / "ideas.txt").write_text("the person's\n")
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{int(time.time()) - IDLE_WORKTREE_SECONDS - 60} +0000")
    path = flow("0000000a", snapshot=True)
    _drop_folder(origin, path)
    runs = RunStore(tmp_path / "project", "code", store=machine_store() if where == "home" else None)
    record = runs.create("r1", "n", "do it", "s")
    record.set(status="paused", worktree={"path": str(path), "branch": "modulus/coding-0000000a", "repo_root": str(origin)})
    store = runs.store if where == "project" else None
    assert _tidy(origin, store) == []
    record.remove()
    assert _tidy(origin, store) == ["modulus/coding-0000000a"]


@pytest.mark.parametrize("based", [True, False])
def test_a_finished_run_keeps_a_snapshot_only_when_the_next_request_would_carry_on_from_it(origin, flow, tmp_path,
                                                                                           monkeypatch, based):
    """It wouldn't, unless the run's record is from before it said which commit is the snapshot."""
    (origin / "ideas.txt").write_text("the person's\n")
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"{int(time.time()) - IDLE_WORKTREE_SECONDS - 60} +0000")
    path = flow("0000000a", snapshot=True)
    base = {"base": git(path, "rev-parse", "HEAD")} if based else {}
    _drop_folder(origin, path)
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    runs = RunStore(tmp_path / "project", "code")
    record = runs.create("r1", "n", "do it", "s")
    record.set(kept_branch={"branch": "modulus/coding-0000000a", "repo_root": str(origin),
                            "origin_branch": _main(origin), **base})
    record.finish("done", 0.0, [])
    following = runs.create("r2", "n", "go on", "s")
    runs.carry_worktree(following)
    assert ("worktree" in following.data) == (not based)
    following.remove()
    assert _tidy(origin, runs.store) == (["modulus/coding-0000000a"] if based else [])


def test_a_persons_branch_under_modulus_is_kept_with_nothing_beyond_main(origin):
    main = _main(origin)
    git(origin, "branch", "modulus/just-made")
    for name, how in (("modulus/my-idea", "--ff-only"), ("modulus/my-merge", "--no-ff")):
        git(origin, "checkout", "-q", "-b", name)
        commit_texts(origin, "work", **{name.split("/")[1]: "1\n"})
        git(origin, "checkout", "-q", main)
        git(origin, "merge", "-q", "--no-edit", how, name)
    assert _tidy(origin) == []
    assert _branches(origin) == {"modulus/just-made", "modulus/my-idea", "modulus/my-merge"}


def test_the_branch_a_merge_puts_a_detached_head_on_is_modulus_own(origin):
    name = f"modulus/detached-{git(origin, 'rev-parse', '--short', 'HEAD')}"
    git(origin, "branch", name)
    assert _tidy(origin) == [name]


def test_a_commit_made_on_a_branch_while_it_is_looked_at_is_kept(origin, monkeypatch):
    git(origin, "branch", "modulus/coding-0000000a")
    work = git(origin, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "just now")
    real = tidying.git

    def commits_meanwhile(folder, *args, **options):
        done = real(folder, *args, **options)
        if any(arg.startswith("--merged=") for arg in args):
            git(origin, "update-ref", "refs/heads/modulus/coding-0000000a", work)
        return done
    monkeypatch.setattr(tidying, "git", commits_meanwhile)
    assert _tidy(origin) == [] and git(origin, "rev-parse", "modulus/coding-0000000a") == work


def test_a_landed_branch_is_kept_while_a_run_is_at_work_on_it_or_its_runs_cant_be_read(origin, flow, tmp_path):
    name = _landed_branch(origin, flow, "0000000a")
    runs = RunStore(tmp_path / "project", "code")
    record = runs.create("r1", "n", "do it", "s")
    record.set(status="waiting", worktree={"branch": name})
    assert _tidy(origin, runs.store) == []
    record.set(status="failed")

    def unreadable(prefix):
        raise OSError("no such disk")
    assert _tidy(origin, SimpleNamespace(root="gone", list=unreadable)) == []
    assert _tidy(origin, runs.store) == [name]


def test_no_branch_is_deleted_without_the_lock_that_keeps_new_worktrees_out(origin, flow):
    name = _landed_branch(origin, flow, "0000000a")
    lock = origin / ".git" / worktree.BRANCHES_LOCK
    lock.mkdir()        # so it can't be opened
    assert _tidy(origin) == []
    lock.rmdir()
    assert _tidy(origin) == [name]


def test_branches_that_are_not_modulus_own_are_kept_though_they_landed(origin, flow):
    for name in ("feature/mine", "modulus/my-idea"):
        git(origin, "checkout", "-q", "-b", name)
        work = commit_texts(origin, "work", **{name.split("/")[1]: "1\n"})
        git(origin, "checkout", "-q", "-")
        _squash(origin, work)
    assert _tidy(origin) == []
    assert git(origin, "branch", "--list", "feature/mine", "modulus/my-idea")


def test_a_branch_named_modulus_is_not_a_flow_branch(origin):
    git(origin, "branch", "modulus")
    assert _tidy(origin) == [] and git(origin, "branch", "--list", "modulus")


def test_a_branch_with_an_unfinished_update_is_kept_and_so_is_what_a_kept_one_set_aside(origin, flow):
    path = flow("0000000a")
    work = commit_texts(path, "work", new="1\n")
    other = flow("0000000b")
    commit_texts(other, "not landed", other="1\n")
    git(origin, "update-ref", "refs/modulus/update/modulus/coding-0000000a", work)
    git(origin, "update-ref", "refs/modulus/set-aside/modulus/coding-0000000b/abc", work)
    _squash(origin, work)
    _mark(path)
    _age(path)
    assert _tidy(origin) == [] and path.is_dir()
    _drop_folder(origin, path)
    assert _tidy(origin) == []
    git(origin, "update-ref", "-d", "refs/modulus/update/modulus/coding-0000000a")
    assert _tidy(origin) == ["modulus/coding-0000000a"]
    assert git(origin, "for-each-ref", "refs/modulus/set-aside")


# ---------- worktrees ----------

def test_a_worktree_no_flow_marked_has_to_be_idle_first(origin, flow):
    """A flow of an older Modulus may be using it."""
    path = flow("0000000a")
    _squash(origin, commit_texts(path, "work", new="1\n"))
    assert _tidy(origin) == [] and path.is_dir()
    _age(path)
    assert _tidy(origin) == ["modulus/coding-0000000a"] and not path.exists()


@pytest.mark.parametrize("snapshot", [False, True])
def test_a_detached_worktree_goes_only_when_its_work_landed_and_it_is_clean(origin, flow, snapshot):
    if snapshot:
        (origin / "ideas.txt").write_text("the person's\n")
    paths = {name: flow(digits, snapshot) for name, digits in
             (("landed", "0000000a"), ("not", "0000000b"), ("changed", "0000000c"), ("untracked", "0000000d"))}
    for name, path in paths.items():
        work = commit_texts(path, "work", **{name: "1\n"})
        if name != "not":
            _squash(origin, work)
        git(path, "checkout", "-q", "--detach")
        git(origin, "branch", "-D", git(path, "log", "-g", "-1", "--format=%gs").split()[3])
        _mark(path)
    (paths["changed"] / "changed.txt").write_text("2\n")
    (paths["untracked"] / "left.txt").write_text("1\n")
    git(origin, "config", "status.showUntrackedFiles", "no")
    for path in paths.values():
        _age(path)
    _tidy(origin)
    assert {name for name, path in paths.items() if path.exists()} == {"not", "changed", "untracked"}


def test_worktrees_that_are_not_modulus_own_are_kept(origin, tmp_path):
    kept = {"mine": [], "modulus-flow-mine": [], "modulus-flow-topic": ["-b", "topic"]}
    for name, options in kept.items():
        git(origin, "worktree", "add", "-q", *(options or ["--detach"]), str(tmp_path / name))
        _age(tmp_path / name)
    _tidy(origin)
    assert all((tmp_path / name).is_dir() for name in kept)


def test_a_flow_branch_in_a_folder_modulus_did_not_make_keeps_it_though_its_work_landed(origin, flow, tmp_path, monkeypatch):
    named, elsewhere = tmp_path / "my-folder", flow("0000000b")
    git(origin, "worktree", "add", "-q", "-b", "modulus/coding-0000000a", str(named))
    for path in (named, elsewhere):
        _squash(origin, commit_texts(path, "work", **{path.name: "1\n"}))
        _mark(path)
    with monkeypatch.context() as moved:
        moved.setattr(tidying.tempfile, "tempdir", str(tmp_path / "another-temporary-folder"))
        assert _tidy(origin) == [] and elsewhere.is_dir()
    assert _tidy(origin) == ["modulus/coding-0000000b"] and named.is_dir() and not elsewhere.exists()


def test_a_commit_made_in_a_detached_worktree_while_it_is_looked_at_is_kept(origin, flow, monkeypatch):
    path = flow("0000000a")
    _squash(origin, commit_texts(path, "work", new="1\n"))
    git(path, "checkout", "-q", "--detach")
    _mark(path)
    real = tidying.git

    def commits_meanwhile(folder, *args, **options):
        done = real(folder, *args, **options)
        if "status" in args:
            commit_texts(path, "just now", more="1\n")
        return done
    monkeypatch.setattr(tidying, "git", commits_meanwhile)
    _tidy(origin)
    assert (path / "more.txt").is_file()


@pytest.mark.parametrize("queued", ["modulus/coding-0000000a", "modulus/another-name"])
def test_a_worktree_whose_merge_is_queued_stays_though_its_work_landed(origin, flow, queued):
    """By its branch, or by its folder alone."""
    path = flow("0000000a")
    _squash(origin, commit_texts(path, "work", new="1\n"))
    _mark(path)
    _age(path)
    merge = QueuedMerge(str(origin), queued, str(path), lambda stopped: ({}, ""), lambda outcome: None)
    try:
        assert _tidy(origin) == [] and path.is_dir()
    finally:
        merge.withdraw()
    assert _tidy(origin) == ["modulus/coding-0000000a"] and not path.exists()


def test_a_worktree_with_landed_work_goes_with_its_branch_once_no_run_waits_in_it(origin, flow, tmp_path):
    path = flow("0000000a")
    _squash(origin, commit_texts(path, "work", new="1\n"))
    _mark(path)
    runs = RunStore(tmp_path / "project", "code")
    record = runs.create("r1", "n", "do it", "s")
    record.set(status="waiting", worktree={"path": str(path), "branch": "modulus/coding-0000000a"})
    assert _tidy(origin, runs.store) == [] and path.is_dir()
    record.set(status="failed")
    assert _tidy(origin, runs.store) == ["modulus/coding-0000000a"] and not path.exists()


def test_a_flow_at_work_keeps_its_worktree_whatever_it_looks_like(origin, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    with open_flow_worktree("coding"):
        path = Path(WORKSPACE_OVERRIDE.get())
        assert _tidy(origin) == [] and path.is_dir()                # nothing on it yet
        _squash(origin, commit_texts(path, "work", new="1\n"))
        _age(path)
        assert _tidy(origin) == [] and path.is_dir()
        with pytest.raises(KeyboardInterrupt), open_flow_worktree("coding"):
            other = Path(WORKSPACE_OVERRIDE.get())
            _squash(origin, commit_texts(other, "more", more="1\n"))
            raise KeyboardInterrupt
        assert other.is_dir()                                       # a stopped flow leaves it, and isn't using it
        wait_for_tidying()
        _tidy(origin)
        assert not other.exists() and path.is_dir()


def test_a_worktree_a_step_handed_over_is_left_as_it_is(origin, tmp_path, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    record = RunStore(tmp_path / "project", "code").create("r1", "n", "do it", "s")
    with open_flow_worktree("coding", record.checkpoint("coding")):
        here = current_flow_worktree()
        assert here is not None
        (Path(here.path) / "new.txt").write_text("1\n")
        here.hand_over()
    assert git(here.path, "status", "--porcelain") == "?? new.txt"
    assert _branches(origin) == {git(here.path, "branch", "--show-current")}
    assert here.released.is_set() and "worktree" not in record.data


def test_a_branch_stays_when_git_cant_tell_whether_it_has_work(origin, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    with open_flow_worktree("coding"):
        commit_texts(Path(WORKSPACE_OVERRIDE.get()), "work", new="1\n")
        git(origin, "branch", "-m", "renamed")       # what the flow's work would be counted from
    assert len(_branches(origin)) == 1


def test_a_merge_that_lands_after_its_flow_failed_leaves_a_folder_the_next_flow_removes(origin, tmp_path, monkeypatch):
    """What left the detached worktrees: the merge step timed out, and its thread landed the work after the flow ended."""
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    runs = RunStore(tmp_path / "project", "code")
    record, flow_ended, landed = runs.create("r1", "n", "do it", "s"), threading.Event(), []

    def merge(path, branch):
        flow_ended.wait(30)
        landed.append(merge_flow_branch(str(origin), _main(origin), branch, worktree=str(path)))
    with pytest.raises(TimeoutError), open_flow_worktree("coding", record.checkpoint("coding")):
        path = Path(WORKSPACE_OVERRIDE.get())
        commit_texts(path, "work", new="1\n")
        thread = threading.Thread(target=merge, args=(path, git(path, "branch", "--show-current")))
        thread.start()
        raise TimeoutError
    record.set(status="failed")
    flow_ended.set()
    thread.join()
    assert landed[0][0] and path.is_dir() and not _branches(origin)
    assert not git(path, "branch", "--show-current")
    again = runs.get("r1")
    again.set(status="running")
    with open_flow_worktree("coding", again.checkpoint("coding")):
        # The resumed run finds its work: it's on the origin branch, which its new worktree starts from
        assert (Path(WORKSPACE_OVERRIDE.get()) / "new.txt").read_text() == "1\n"
    with open_flow_worktree("coding"):
        wait_for_tidying()
        assert not path.exists()


@pytest.mark.parametrize("folder_left", [True, False])
def test_a_stopped_run_still_finds_work_that_did_not_land(origin, tmp_path, monkeypatch, folder_left):
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    runs = RunStore(tmp_path / "project", "code")
    record = runs.create("r1", "n", "do it", "s")
    with pytest.raises(KeyboardInterrupt), open_flow_worktree("coding", record.checkpoint("coding")):
        path = Path(WORKSPACE_OVERRIDE.get())
        (path / "new.txt").write_text("work\n")
        raise KeyboardInterrupt
    record.set(status="paused")
    wait_for_tidying()      # the stopped flow's own: it holds each worktree it looks at
    if not folder_left:
        _age(path)
    _tidy(origin, runs.store)
    assert path.is_dir() == folder_left
    record.set(status="running")
    with open_flow_worktree("coding", record.checkpoint("coding")):
        assert (Path(WORKSPACE_OVERRIDE.get()) / "new.txt").read_text() == "work\n"


# ---------- in the background ----------

def _landed_branch(origin, flow, digits):
    """A branch whose work landed, without a worktree: tidying deletes it."""
    path = flow(digits)
    _squash(origin, commit_texts(path, "work", **{f"n{digits}": "1\n"}))
    _drop_folder(origin, path)
    return f"modulus/coding-{digits}"


def test_a_flow_starts_without_waiting_for_tidying_and_only_one_tidies_at_a_time(origin, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    go_on, began = threading.Event(), []

    def tidy(*args):
        began.append(args)
        assert go_on.wait(30)
    monkeypatch.setattr(tidying, "tidy_flow_branches", tidy)
    try:
        with open_flow_worktree("coding"):
            assert Path(WORKSPACE_OVERRIDE.get() or "").name.startswith("modulus-flow-")
            deadline = time.monotonic() + 30
            while not began and time.monotonic() < deadline:
                time.sleep(0.01)
            with open_flow_worktree("coding"):
                others = [t for t in threading.enumerate() if t.name == tidying._TIDY_THREAD]
                while sum(t.is_alive() for t in others) > 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert len(began) == 1 and sum(t.is_alive() for t in others) == 1
    finally:
        go_on.set()


def test_tidying_that_fails_says_nothing_and_the_next_flow_tidies(origin, flow, monkeypatch, capfd):
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    name = _landed_branch(origin, flow, "0000000a")
    with monkeypatch.context() as broken:
        broken.setattr(tidying, "list_worktrees", lambda repo_root: 1 / 0)
        with open_flow_worktree("coding"):
            wait_for_tidying()
    assert name in _branches(origin) and capfd.readouterr() == ("", "")
    with open_flow_worktree("coding"):
        wait_for_tidying()
        assert name not in _branches(origin)


def test_a_branch_is_not_deleted_while_a_worktree_is_made_on_it(origin, flow, tmp_path, monkeypatch):
    """git makes the branch first: until the worktree is there, nothing else says that it's in use."""
    name, real, at_the_lock = _landed_branch(origin, flow, "0000000a"), tidying.repo_lock, threading.Event()

    def lock(repo_root, lock_name, **how):
        if threading.current_thread() is thread:
            at_the_lock.set()
        return real(repo_root, lock_name, **how)
    removed = []
    thread = threading.Thread(target=lambda: removed.extend(_tidy(origin)))
    monkeypatch.setattr(tidying, "repo_lock", lock)
    with worktree.making_worktree(str(origin)):
        thread.start()
        assert at_the_lock.wait(30)
        thread.join(0.3)
        assert thread.is_alive() and name in _branches(origin)
        git(origin, "worktree", "add", "-q", str(tmp_path / "resumed"), name)
    thread.join(30)
    assert removed == [] and name in _branches(origin)


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("kind", ["new", "snapshot", "resumed"])
def test_a_worktree_just_made_survives_tidying_before_its_flow_holds_it(origin, tmp_path, monkeypatch, kind, marked):
    """Another session tidies after `git worktree add`, or (marked) between making the in-use file and locking it."""
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    runs = RunStore(tmp_path / "project", "code")
    record = runs.create("r1", "n", "do it", "s")
    monkeypatch.setattr(flow_worktree, "tidy_in_background", lambda *args: None)
    if kind == "resumed":       # its work landed another way meanwhile, so only the run says it's in use
        with pytest.raises(KeyboardInterrupt), open_flow_worktree("coding", record.checkpoint("coding")):
            path = Path(WORKSPACE_OVERRIDE.get() or "")
            _squash(origin, commit_texts(path, "work", new="1\n"))
            raise KeyboardInterrupt
        _drop_folder(origin, path)
    if kind == "snapshot":
        (origin / "ideas.txt").write_text("the person's\n")
    real, tidied = flow_worktree.hold_worktree, []

    def hold(path, only_if_free=False):
        if not only_if_free:
            place = worktree.in_use_file(path)
            assert place is not None and not place.exists()
            if marked:
                place.touch()
            tidied.append(_tidy(origin, runs.store))
        return real(path, only_if_free)
    monkeypatch.setattr(flow_worktree, "hold_worktree", hold)
    with open_flow_worktree("coding", record.checkpoint("coding")):
        path = Path(WORKSPACE_OVERRIDE.get() or "")
        assert tidied == [[]] and (path / "shared.txt").is_file()
        assert git(path, "branch", "--show-current") in _branches(origin)


def test_flows_make_their_worktrees_under_the_lock_tidying_waits_for(origin, tmp_path, monkeypatch):
    """A new one, and one made again for a resumed run."""
    monkeypatch.setenv("MODULUS_CWD", str(origin))
    real, free = subprocess.run, []

    def run(args, *rest, **options):
        if "worktree" in args and "add" in args:
            with worktree.repo_lock(str(origin), worktree.BRANCHES_LOCK, wait=False) as alone:
                free.append(alone)
        return real(args, *rest, **options)
    record = RunStore(tmp_path / "project", "code").create("r1", "n", "do it", "s")
    monkeypatch.setattr(flow_worktree, "tidy_in_background", lambda *args: None)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(KeyboardInterrupt), open_flow_worktree("coding", record.checkpoint("coding")):
        path = Path(WORKSPACE_OVERRIDE.get())
        commit_texts(path, "work", new="1\n")
        raise KeyboardInterrupt
    _drop_folder(origin, path)
    with open_flow_worktree("coding", record.checkpoint("coding")):
        assert (Path(WORKSPACE_OVERRIDE.get()) / "new.txt").exists()
    assert free == [False, False]


# ---------- how long it takes ----------

def _count_looks(monkeypatch):
    asked, real = [], tidying._Landed._look
    monkeypatch.setattr(tidying._Landed, "_look", lambda self, *args: asked.append(args[2]) or real(self, *args))
    return asked


def test_what_had_not_landed_is_looked_at_again_only_when_main_changes_its_files(origin, flow, monkeypatch):
    path = flow("0000000a")
    work = commit_texts(path, "work", new="1\n")
    _drop_folder(origin, path)
    asked = _count_looks(monkeypatch)
    _tidy(origin)
    _tidy(origin)
    commit_texts(origin, "main moves", other="1\n")
    _tidy(origin)
    assert asked == [work]
    _squash(origin, work)
    assert _tidy(origin) == ["modulus/coding-0000000a"] and asked == [work, work]
    _tidy(origin)
    assert json.loads((origin / ".git" / "modulus-not-landed.json").read_text()) == {}


def test_out_of_time_the_rest_waits_for_the_next_flow_and_none_is_passed_over_for_ever(origin, flow, monkeypatch):
    tips = set()
    for digits in ("0000000a", "0000000b", "0000000c"):
        path = flow(digits)
        tips.add(commit_texts(path, "work", **{f"n{digits}": "1\n"}))
        _drop_folder(origin, path)
    asked = _count_looks(monkeypatch)
    real = time.monotonic
    # Each look takes all the time there is
    monkeypatch.setattr(tidying.time, "monotonic", lambda: real() + len(asked) * tidying.TIDY_SECONDS * 2)
    for turn in range(3):
        # Each move of main touches a file of every branch
        commit_texts(origin, "main moves", **{f"n{digits}": f"main {turn}\n" for digits in ("0000000a", "0000000b", "0000000c")})
        asked_before = len(asked)
        assert _tidy(origin) == [] and len(asked) == asked_before + 1
    assert set(asked) == tips


# ---------- with the code flow ----------

def test_merged_flow_branches_and_dead_worktrees_are_tidied_but_unmerged_work_is_kept(repo, tmp_path):
    from modulus.core.git.tidying import tidy_flow_branches

    git(repo, "branch", "modulus/code-0000000a")
    git(repo, "checkout", "-q", "-b", "modulus/code-unmerged")
    (repo / "extra.py").write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Unmerged work")
    git(repo, "checkout", "-q", "-")
    busy = tmp_path / "busy"
    git(repo, "worktree", "add", "-q", "-b", "modulus/code-running", str(busy))
    dead = tmp_path / "dead"
    git(repo, "worktree", "add", "-q", "--detach", str(dead))
    shutil.rmtree(dead)                                   # the temp folder was cleaned away
    git(repo, "branch", "feature/mine")                  # not a flow branch: never touched
    origin = git(repo, "branch", "--show-current")

    removed = tidy_flow_branches(str(repo), origin)
    branches = git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert removed == ["modulus/code-0000000a"]
    assert "modulus/code-unmerged" in branches and "modulus/code-running" in branches and "feature/mine" in branches
    assert str(dead) not in git(repo, "worktree", "list")


def test_a_flow_worktree_idle_for_a_day_is_removed_but_its_branch_kept(repo, tmp_path):
    from modulus.core.git.tidying import IDLE_WORKTREE_SECONDS, tidy_flow_branches

    def flow_worktree(name, idle):
        path = tmp_path / f"modulus-flow-coding-{name}"
        git(repo, "worktree", "add", "-q", "-b", f"modulus/coding-{name}", str(path))
        (path / "work.py").write_text("x = 1\n")
        git(path, "add", "-A")
        git(path, "commit", "-qm", "Work of a paused run")
        if idle:
            old = time.time() - IDLE_WORKTREE_SECONDS - 60
            git_dir = Path(git(path, "rev-parse", "--absolute-git-dir"))
            for place in [*path.rglob("*"), path, *(git_dir / n for n in ("HEAD", "index", "logs/HEAD"))]:
                if place.exists():
                    os.utime(place, (old, old))
        return path

    stale = flow_worktree("stale", idle=True)
    recent = flow_worktree("recent", idle=False)
    dirty = flow_worktree("dirty", idle=True)
    (dirty / "work.py").write_text("x = 2\n")
    old = time.time() - IDLE_WORKTREE_SECONDS - 60
    os.utime(dirty / "work.py", (old, old))
    tidy_flow_branches(str(repo), git(repo, "branch", "--show-current"))
    listed = git(repo, "worktree", "list")
    assert str(stale) not in listed and not stale.exists()
    assert str(recent) in listed and str(dirty) in listed
    # The paused run's work stays on its branch, for a resume to make the worktree again
    assert "modulus/coding-stale" in git(repo, "branch", "--format=%(refname:short)").split()
