# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shared git worktree and merge-lock utilities for isolated agent and flow execution."""

import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

_WORKTREE_APPLY_LOCK = threading.Lock()
_MERGE_THREAD_LOCK = threading.Lock()


def _snapshot_working_tree(repo_root: str) -> str:
    """Create a temporary commit of the working tree (tracked + untracked) without touching the real index."""
    fd, tmp_idx = tempfile.mkstemp(prefix="modulus-idx-")
    os.close(fd)
    os.unlink(tmp_idx)
    env = {
        **os.environ,
        "GIT_INDEX_FILE": tmp_idx,
        "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "Modulus"),
        "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "modulus@local"),
        "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "Modulus"),
        "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "modulus@local"),
    }
    try:
        add = subprocess.run(["git", "-C", repo_root, "add", "-A"], capture_output=True, text=True, env=env, timeout=60)
        if add.returncode != 0:
            raise RuntimeError(f"couldn't snapshot working tree: {add.stderr.strip() or add.stdout.strip()}")
        tree = subprocess.run(["git", "-C", repo_root, "write-tree"], capture_output=True, text=True, env=env, timeout=60)
        if tree.returncode != 0:
            raise RuntimeError(f"couldn't write snapshot tree: {tree.stderr.strip() or tree.stdout.strip()}")
        tree_oid = tree.stdout.strip()
        has_head = subprocess.run(["git", "-C", repo_root, "rev-parse", "--verify", "HEAD"],
                                  capture_output=True, text=True, timeout=60).returncode == 0
        cmd = ["git", "-C", repo_root, "commit-tree", tree_oid, "-m", "modulus worktree snapshot"]
        if has_head:
            cmd[4:4] = ["-p", "HEAD"]
        commit = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
        if commit.returncode != 0:
            raise RuntimeError(f"couldn't create snapshot commit: {commit.stderr.strip() or commit.stdout.strip()}")
        return commit.stdout.strip()
    finally:
        if os.path.exists(tmp_idx):
            os.unlink(tmp_idx)


@contextmanager
def _git_merge_lock(repo_root: str):
    """Serialize merges into `repo_root` across both threads and separate OS processes."""
    common = subprocess.run(
        ["git", "-C", repo_root, "rev-parse", "--git-common-dir"],
        capture_output=True, text=True,
    )
    lock_dir = Path(common.stdout.strip()) if common.returncode == 0 else Path(repo_root) / ".git"
    if not lock_dir.is_absolute():
        lock_dir = Path(repo_root) / lock_dir
    lock_path = lock_dir / "modulus-merge.lock"
    with _MERGE_THREAD_LOCK:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is None:
            yield
            return
        lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def merge_flow_branch(
    origin_workspace: str,
    origin_branch: str,
    branch: str,
    worktree: Optional[str] = None,
    delete_branch: bool = True,
) -> tuple[bool, str]:
    """
    Safely merge an isolated flow branch back into `origin_branch` in `origin_workspace`.

    Acquires a cross-process lock so concurrent sessions and /parallel tasks don't race on
    .git/index.lock. If `origin_workspace` has uncommitted changes, temporarily stashes them
    around the merge and restores them afterwards; if the stash pop or merge conflicts, rolls
    back cleanly and leaves `branch` intact for manual resolution. When `delete_branch` is True,
    deletes `branch` after a successful merge.
    """
    with _git_merge_lock(origin_workspace):
        cur = subprocess.run(
            ["git", "-C", origin_workspace, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True,
        )
        current_branch = cur.stdout.strip() if cur.returncode == 0 else ""
        if origin_branch and origin_branch != "HEAD" and current_branch != origin_branch:
            return (
                False,
                f"Origin checkout ({origin_workspace}) is on '{current_branch}', not '{origin_branch}'. "
                f"Kept branch {branch}.",
            )

        head = subprocess.run(
            ["git", "-C", origin_workspace, "rev-parse", "HEAD"],
            capture_output=True, text=True,
        )
        pre_merge_head = head.stdout.strip() if head.returncode == 0 else ""

        status = subprocess.run(
            ["git", "-C", origin_workspace, "status", "--porcelain"],
            capture_output=True, text=True,
        )
        stashed = False
        if status.returncode == 0 and status.stdout.strip():
            before_stash = subprocess.run(
                ["git", "-C", origin_workspace, "rev-parse", "--verify", "-q", "refs/stash"],
                capture_output=True, text=True,
            ).stdout.strip()
            stash = subprocess.run(
                ["git", "-C", origin_workspace, "stash", "push", "--include-untracked",
                 "-m", f"modulus-auto-stash-{branch}"],
                capture_output=True, text=True,
            )
            if stash.returncode != 0:
                err = (stash.stderr or stash.stdout).strip()
                return (
                    False,
                    f"Could not stash uncommitted changes in {origin_workspace}: {err}. Kept branch {branch}.",
                )
            after_stash = subprocess.run(
                ["git", "-C", origin_workspace, "rev-parse", "--verify", "-q", "refs/stash"],
                capture_output=True, text=True,
            ).stdout.strip()
            stashed = bool(after_stash and after_stash != before_stash)

        merge = subprocess.run(
            ["git", "-C", origin_workspace, "merge", "--no-edit", branch],
            capture_output=True, text=True,
        )
        if merge.returncode != 0:
            err = (merge.stderr or merge.stdout).strip()
            subprocess.run(["git", "-C", origin_workspace, "merge", "--abort"], capture_output=True)
            if stashed:
                subprocess.run(["git", "-C", origin_workspace, "stash", "pop"], capture_output=True)
            return (
                False,
                f"Merge conflict merging {branch} into {origin_branch}: {err}. "
                f"Aborted merge and kept branch {branch}.",
            )

        if stashed:
            pop = subprocess.run(
                ["git", "-C", origin_workspace, "stash", "pop"],
                capture_output=True, text=True,
            )
            if pop.returncode != 0:
                if pre_merge_head:
                    subprocess.run(
                        ["git", "-C", origin_workspace, "reset", "--hard", pre_merge_head],
                        capture_output=True,
                    )
                # Remove untracked files that the failed stash pop already unpacked so the
                # recovery stash pop doesn't abort with "already exists, no checkout".
                untracked = subprocess.run(
                    ["git", "-C", origin_workspace, "ls-tree", "-r", "-z", "--name-only", "stash@{0}^3"],
                    capture_output=True,
                )
                if untracked.returncode == 0 and untracked.stdout:
                    root_path = Path(origin_workspace).resolve()
                    for raw_name in untracked.stdout.split(b"\x00"):
                        if not raw_name:
                            continue
                        rel = Path(raw_name.decode("utf-8", errors="surrogateescape"))
                        if rel.is_absolute() or ".." in rel.parts:
                            continue
                        target = root_path / rel
                        parent = target.parent.resolve()
                        if parent != root_path and root_path not in parent.parents:
                            continue
                        if target.is_symlink() or (target.exists() and not target.is_dir()):
                            target.unlink(missing_ok=True)
                recovery = subprocess.run(
                    ["git", "-C", origin_workspace, "stash", "pop"],
                    capture_output=True, text=True,
                )
                if recovery.returncode == 0:
                    return (
                        False,
                        f"Uncommitted changes in {origin_workspace} conflict with {branch}. "
                        f"Restored your working tree and kept branch {branch}; merge it once those edits "
                        f"are committed or stashed.",
                    )
                return (
                    False,
                    f"Uncommitted changes in {origin_workspace} conflict with {branch}. "
                    f"Rolled back the merge and kept branch {branch}, but could not auto-pop stash@{{0}}; "
                    f"your uncommitted edits are preserved in `git stash list`.",
                )

        if delete_branch:
            if worktree:
                subprocess.run(["git", "-C", worktree, "checkout", "--detach"], capture_output=True)
            subprocess.run(["git", "-C", origin_workspace, "branch", "-d", branch], capture_output=True)
            return (True, f"Merged {branch} into {origin_branch} and deleted {branch}.")
        return (True, f"Merged {branch} into {origin_branch}.")


@contextmanager
def _flow_worktree(flow_name: str):
    """
    Run a flow in its own git worktree and branch so concurrent flow runs (or multiple terminal
    instances) don't collide on the working tree. Subagents with isolation = "worktree" inherit
    WORKSPACE_OVERRIDE and automatically branch from this flow's branch.
    """
    from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
    base = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()
    top = subprocess.run(["git", "-C", base, "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if top.returncode != 0:
        yield
        return
    repo_root = top.stdout.strip()
    orig_br = subprocess.run(["git", "-C", repo_root, "rev-parse", "--abbrev-ref", "HEAD"],
                             capture_output=True, text=True)
    origin_branch = orig_br.stdout.strip() if orig_br.returncode == 0 else "HEAD"
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", flow_name).strip("-") or "flow"
    branch = f"modulus/{safe_name}-{secrets.token_hex(4)}"
    wt_dir = tempfile.mkdtemp(prefix=f"modulus-flow-{safe_name}-")
    add = subprocess.run(["git", "-C", repo_root, "worktree", "add", "-b", branch, wt_dir, "HEAD"],
                         capture_output=True, text=True)
    if add.returncode != 0:
        shutil.rmtree(wt_dir, ignore_errors=True)
        yield
        return
    tok_ws = WORKSPACE_OVERRIDE.set(wt_dir)
    tok_orig_ws = ORIGIN_WORKSPACE.set(repo_root)
    tok_orig_br = ORIGIN_BRANCH.set(origin_branch)
    try:
        yield
    finally:
        WORKSPACE_OVERRIDE.reset(tok_ws)
        ORIGIN_WORKSPACE.reset(tok_orig_ws)
        ORIGIN_BRANCH.reset(tok_orig_br)
        subprocess.run(["git", "-C", repo_root, "worktree", "remove", "--force", wt_dir],
                       capture_output=True)
        shutil.rmtree(wt_dir, ignore_errors=True)
        # Clean up the branch if it has no unmerged commits relative to the origin branch (or HEAD)
        ref = origin_branch if origin_branch else "HEAD"
        ahead = subprocess.run(
            ["git", "-C", repo_root, "rev-list", "--count", f"{ref}..{branch}"],
            capture_output=True, text=True,
        )
        if ahead.returncode == 0 and ahead.stdout.strip() == "0":
            subprocess.run(["git", "-C", repo_root, "branch", "-D", branch], capture_output=True)
