# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a flow's worktree is made of: the snapshot of the person's files it starts from, and the marks that say it's in use."""

import os
import shutil
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import IO

from modulus.core.git.branches import is_ancestor
from modulus.core.git.run import git
from modulus.core.state.files import hold_file

# The message of the commit that carries the person's uncommitted files into a flow's worktree
SNAPSHOT_MESSAGE = "modulus worktree snapshot"
# The subject of the commit a stopped or failed run's leftover work gets when its worktree closes; the merge step
# folds these back into its own commit, with the real message, when the run is resumed
LEFTOVER_MESSAGE = "modulus: uncommitted work from run"

# In a flow worktree's own git folder: a file its flow holds a lock on for as long as it uses the worktree
_IN_USE = "modulus-in-use"
# In the repository's git folder: held (shared) while a worktree is made on a flow branch, and alone while tidying deletes one
_BRANCHES_LOCK = "modulus-branches.lock"

_WORKTREE_APPLY_LOCK = threading.Lock()


def _snapshot_working_tree(repo_root: str) -> str:
    """Create a temporary commit of the working tree (tracked + untracked) without touching the real index."""
    fd, tmp_idx = tempfile.mkstemp(prefix="modulus-idx-")
    os.close(fd)
    os.unlink(tmp_idx)
    env = {
        "GIT_INDEX_FILE": tmp_idx,
        "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "Modulus"),
        "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "modulus@local"),
        "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "Modulus"),
        "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "modulus@local"),
    }
    try:
        # Start from the real index: in an empty one every file is untracked, so `add -A` would drop the tracked files
        # an ignore rule covers (.modulus/skills/ when .modulus/ is excluded). copy2 keeps the index's time, which git
        # compares with the files' times to notice edits made just after it was written.
        index = git(repo_root, "rev-parse", "--git-path", "index", timeout=60)
        if index.returncode != 0:
            raise RuntimeError(f"couldn't find the git index: {index.stderr.strip() or index.stdout.strip()}")
        real_idx = Path(repo_root) / index.stdout.strip()
        if real_idx.is_file():
            shutil.copy2(real_idx, tmp_idx)
        add = git(repo_root, "add", "-A", env=env, timeout=60)
        if add.returncode != 0:
            raise RuntimeError(f"couldn't snapshot working tree: {add.stderr.strip() or add.stdout.strip()}")
        tree = git(repo_root, "write-tree", env=env, timeout=60)
        if tree.returncode != 0:
            raise RuntimeError(f"couldn't write snapshot tree: {tree.stderr.strip() or tree.stdout.strip()}")
        tree_oid = tree.stdout.strip()
        has_head = git(repo_root, "rev-parse", "--verify", "HEAD", timeout=60).returncode == 0
        parent = ["-p", "HEAD"] if has_head else []
        commit = git(repo_root, "commit-tree", *parent, tree_oid, "-m", SNAPSHOT_MESSAGE, env=env, timeout=60)
        if commit.returncode != 0:
            raise RuntimeError(f"couldn't create snapshot commit: {commit.stderr.strip() or commit.stdout.strip()}")
        return commit.stdout.strip()
    finally:
        if os.path.exists(tmp_idx):
            os.unlink(tmp_idx)


def _snapshot_at_start(folder: str, ref: str) -> str | None:
    """
    The snapshot of the person's files the flow branch `ref` (or a worktree's HEAD) was made from. Its reflog says so, not
    a commit's subject: a snapshot an agent amended has its work in it, under the same subject.
    """
    log = git(folder, "log", "-g", "--format=%H%x1f%gs%x1f%s", ref, "--").stdout.splitlines()
    if not log:
        return None
    sha, how, subject = (log[-1].split("\x1f") + ["", ""])[:3]
    made_here = not how or how.startswith("branch: Created from")
    return sha if made_here and subject == SNAPSHOT_MESSAGE and is_ancestor(folder, sha, ref) else None


def uncommitted_files(repo_root: str) -> list[str]:
    """The files changed or new in the checkout at `repo_root`, which no commit has."""
    status = git(repo_root, "status", "--porcelain")
    return [line[3:] for line in status.stdout.splitlines()] if status.returncode == 0 else []


def has_work(info: dict) -> bool:
    """Whether a kept worktree, for a new request in this workspace, has work the origin branch doesn't."""
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE

    def said(folder: str, *args: str) -> str | None:
        done = git(folder, *args)
        return done.stdout.strip() if done.returncode == 0 else None

    root, branch, path = info.get("repo_root"), info.get("branch"), info.get("path")
    if not root or not branch or not os.path.isdir(root):
        return False
    folder = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()
    here = said(folder, "rev-parse", "--show-toplevel")
    origin = info.get("origin_branch") or "HEAD"
    # On another branch now: the work would be merged into the one it started from, behind the person's back
    if here != root or (origin != "HEAD" and said(root, "rev-parse", "--abbrev-ref", "HEAD") != origin):
        return False
    # From a snapshot of the person's checkout, the snapshot itself isn't work
    ahead = said(root, "rev-list", "--count", f"{info.get('base') or origin}..refs/heads/{branch}")
    if ahead is None:
        return False
    return ahead != "0" or bool(path and os.path.isdir(path) and said(path, "status", "--porcelain"))


def _worktrees(repo_root: str) -> list[dict[str, str]]:
    """The repository's worktrees as git lists them, the main one first: `worktree`, `HEAD`, and `branch` if on one."""
    listed = git(repo_root, "worktree", "list", "--porcelain").stdout
    trees: list[dict[str, str]] = []
    for line in listed.splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            trees.append({})
        if key:
            trees[-1][key] = value.removeprefix("refs/heads/") if key == "branch" else value
    return trees


def _in_use_file(path: str) -> Path | None:
    """The file that says a flow uses the worktree at `path`; None when that isn't a linked worktree."""
    found = git(path, "rev-parse", "--absolute-git-dir")
    own = Path(found.stdout.strip())
    return own / _IN_USE if found.returncode == 0 and own.parent.name == "worktrees" else None


def _hold_worktree(path: str, only_if_free: bool = False) -> IO[bytes] | None:
    """
    Mark the worktree at `path` as in use until what this returns is closed, or its process ends, however it ends. Flows
    share the mark. `only_if_free` is for removing the worktree: None when a flow uses it.
    """
    place = _in_use_file(path)
    if place is None:
        return None
    try:
        return hold_file(place, shared=not only_if_free, wait=not only_if_free)
    except OSError:
        return None


@contextmanager
def _repo_lock(repo_root: str, name: str, *, shared: bool = False, wait: bool = True):
    """
    Hold the lock file `name` in the repository's git folder, across processes and threads (see hold_file). Yields
    whether it's held: not without `wait` when another has it, or when the file can't be opened.
    """
    common = git(repo_root, "rev-parse", "--git-common-dir").stdout.strip()
    try:
        held = hold_file(Path(repo_root) / (common or ".git") / name, shared=shared, wait=wait)
    except OSError:
        yield False
        return
    with held:
        yield True


def _making_worktree(repo_root: str):
    """
    Keep tidying from deleting a branch while `git worktree add` runs: git makes or looks up the branch first, and
    protects it from deletion only once the worktree is there. Others can make worktrees at the same time.
    """
    return _repo_lock(repo_root, _BRANCHES_LOCK, shared=True)


def remove_worktree(wt_info: dict | None) -> None:
    """Remove a kept flow worktree directory (e.g. when a run is deleted or pruned)."""
    if not isinstance(wt_info, dict):
        return
    wt_dir = wt_info.get("path")
    repo_root = wt_info.get("repo_root")
    if wt_dir and os.path.isdir(wt_dir):
        if repo_root and os.path.isdir(repo_root):
            git(repo_root, "worktree", "remove", "--force", wt_dir)
        shutil.rmtree(wt_dir, ignore_errors=True)
