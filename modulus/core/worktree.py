# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shared git worktree and merge-lock utilities for isolated agent and flow execution."""

import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import IO, Any

from modulus.core.branches import already_on, commit_tree, git, is_ancestor, merge_trees, work_start

# The message of the commit that carries the person's uncommitted files into a flow's worktree
SNAPSHOT_MESSAGE = "modulus worktree snapshot"
# The subject of the commit a stopped or failed run's leftover work gets when its worktree closes; the merge step
# folds these back into its own commit, with the real message, when the run is resumed
LEFTOVER_MESSAGE = "modulus: uncommitted work from run"

# A flow worktree nothing has touched for this long, with nothing uncommitted, is removed when the next flow starts:
# a paused or failed run keeps its branch and record, and a resume makes the worktree again from the branch (seconds)
IDLE_WORKTREE_SECONDS = 24 * 3600
# How long tidying may look for work that has landed; what it didn't get to waits for the next flow
TIDY_SECONDS = 1.0
# How far back on the origin branch work may have landed to be found, and how many commits it's compared with in full
LANDED_WITHIN_COMMITS = 500
LANDED_TRIES = 5

# A branch _flow_worktree made, modulus/<flow>-<8 hex digits>, or one a merge step put a detached HEAD on,
# modulus/detached-<short commit>. Any other name under modulus/ is the person's
_FLOW_BRANCH = re.compile(r"modulus/([A-Za-z0-9._-]+-[0-9a-f]{8}|detached-[0-9a-f]{4,40})")
# In a flow worktree's own git folder: a file its flow holds a lock on for as long as it uses the worktree
_IN_USE = "modulus-in-use"
# In the repository's git folder: the tips whose work wasn't on the origin branch, and where that was then
_NOT_LANDED = "modulus-not-landed.json"
# There too: held (shared) while a worktree is made on a flow branch, and alone while tidying deletes one
_BRANCHES_LOCK = "modulus-branches.lock"
# There too: held by the one process that is tidying the repository
_TIDY_LOCK = "modulus-tidy.lock"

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
        # Start from the real index: in an empty one every file is untracked, so `add -A` would drop the tracked files
        # an ignore rule covers (.modulus/skills/ when .modulus/ is excluded). copy2 keeps the index's time, which git
        # compares with the files' times to notice edits made just after it was written.
        index = subprocess.run(["git", "-C", repo_root, "rev-parse", "--git-path", "index"],
                               capture_output=True, text=True, timeout=60)
        if index.returncode != 0:
            raise RuntimeError(f"couldn't find the git index: {index.stderr.strip() or index.stdout.strip()}")
        real_idx = Path(repo_root) / index.stdout.strip()
        if real_idx.is_file():
            shutil.copy2(real_idx, tmp_idx)
        add = subprocess.run(["git", "-C", repo_root, "add", "-A"], capture_output=True, text=True, env=env, timeout=60)
        if add.returncode != 0:
            raise RuntimeError(f"couldn't snapshot working tree: {add.stderr.strip() or add.stdout.strip()}")
        tree = subprocess.run(["git", "-C", repo_root, "write-tree"], capture_output=True, text=True, env=env, timeout=60)
        if tree.returncode != 0:
            raise RuntimeError(f"couldn't write snapshot tree: {tree.stderr.strip() or tree.stdout.strip()}")
        tree_oid = tree.stdout.strip()
        has_head = subprocess.run(["git", "-C", repo_root, "rev-parse", "--verify", "HEAD"],
                                  capture_output=True, text=True, timeout=60).returncode == 0
        cmd = ["git", "-C", repo_root, "commit-tree", tree_oid, "-m", SNAPSHOT_MESSAGE]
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
def _git_merge_lock(repo_root: str, stopped: Callable[[], bool] | None = None):
    """
    Serialize merges into `repo_root` across both threads and separate OS processes. `stopped()` turning true ends the
    wait for it with Stopped.
    """
    common = subprocess.run(
        ["git", "-C", repo_root, "rev-parse", "--git-common-dir"],
        capture_output=True, text=True,
    )
    lock_dir = Path(common.stdout.strip()) if common.returncode == 0 else Path(repo_root) / ".git"
    if not lock_dir.is_absolute():
        lock_dir = Path(repo_root) / lock_dir
    lock_path = lock_dir / "modulus-merge.lock"
    from modulus.core.resources.human import clocks_paused

    def wait_for(take: Callable[[bool], bool]) -> None:
        """`take(True)` waits by itself; `take(False)` only tries, so that a stop is seen between two tries."""
        from modulus.core.resources.agent import Stopped

        # Another merge can hold this for as long as it waits its turn to run the tests: that's not this one's time
        with clocks_paused():
            while not take(stopped is None):
                if stopped is not None and stopped():
                    raise Stopped()
                time.sleep(0.1)

    wait_for(lambda wait: _MERGE_THREAD_LOCK.acquire(blocking=wait))
    try:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is None:
            yield
            return
        lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+") as f:
            def take(wait: bool) -> bool:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
                except BlockingIOError:
                    return False
                return True

            wait_for(take)
            try:
                yield
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        _MERGE_THREAD_LOCK.release()


def _check_merged_result(origin_workspace: str, head: str, branch: str, verify, verify_rest=None) -> str | None:
    """
    Why `branch` merged onto `head` is broken, or None: `verify` says when the origin branch moved since `branch`
    forked, and `verify_rest`, if given, when it didn't. Runs in a throwaway worktree so the user's checkout is
    never touched while it runs. A merge that conflicts is left to the real merge to report.
    """
    from modulus.core.resources.agent import Stopped

    def git(*args, cwd=origin_workspace):
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)

    unmoved = git("merge-base", head, branch).stdout.strip() == head
    if unmoved:
        verify = verify_rest
    if verify is None:
        return None
    scratch = tempfile.mkdtemp(prefix="modulus-merge-check-")
    path = str(Path(scratch) / "tree")
    try:
        added = git("worktree", "add", "--detach", path, head)
        if added.returncode != 0:
            # With `verify_rest`, nobody ran everything on this change yet: it can't land unchecked
            return f"couldn't make a worktree to check it in: {added.stderr.strip()}" if verify_rest else None
        # A merge commit even where git could fast-forward: its first parent is the origin branch, for `verify` to
        # compare. Without the person's hooks: they're for the merge that lands
        merged = git("-c", "user.name=modulus", "-c", "user.email=modulus@localhost", "-c", f"core.hooksPath={os.devnull}",
                     "merge", "--no-ff", "--no-edit", branch, cwd=path)
        if merged.returncode != 0:
            return f"couldn't merge it to check it: {(merged.stderr or merged.stdout).strip()}" if unmoved else None
        changed = git("diff", "--name-only", head, "HEAD", cwd=path).stdout.split("\n")
        try:
            return verify(path, [c for c in changed if c])
        except Stopped:
            raise
        except Exception as exc:
            return f"the check of the merged result couldn't run: {exc}"
    finally:
        git("worktree", "remove", "--force", path)
        shutil.rmtree(scratch, ignore_errors=True)


def _check_applied_result(origin_workspace: str, base: str, target: str, verify) -> str | None:
    """
    Why the change from `base` (with the person's uncommitted files) to `target` is broken, or None: `verify`, in a
    throwaway worktree of `target` as a commit on `base`, so that it compares with the person's files as they were.
    """
    from modulus.core.resources.agent import Stopped

    def git(*args, cwd=origin_workspace):
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)

    scratch = tempfile.mkdtemp(prefix="modulus-apply-check-")
    path = str(Path(scratch) / "tree")
    try:
        made = git("-c", "user.name=modulus", "-c", "user.email=modulus@localhost", "commit-tree",
                   f"{target}^{{tree}}", "-p", base, "-m", "The change to check")
        added = git("worktree", "add", "--detach", path, made.stdout.strip()) if made.returncode == 0 else made
        if added.returncode != 0:
            return f"couldn't make a worktree to check it in: {added.stderr.strip()}"
        changed = git("diff", "--name-only", base, target).stdout.split("\n")
        try:
            return verify(path, [c for c in changed if c])
        except Stopped:
            raise
        except Exception as exc:
            return f"the check couldn't run: {exc}"
    finally:
        git("worktree", "remove", "--force", path)
        shutil.rmtree(scratch, ignore_errors=True)


# How _replay_after starts its reason when the change applied, and then a check of it failed
_CHECK_FAILED = "a check failed on the change applied without your uncommitted files"


def _on_moved_origin(origin_workspace: str, head: str, branch: str, base: str, target: str) -> tuple[str, str] | None:
    """
    The person's files and then the change, as two commits on `head`, when the origin branch got commits that `branch`
    was checked without: `base` and `target` (see _flatten_merges) merged onto it. None when it didn't, or when git can't
    merge them without a conflict.
    """
    if is_ancestor(origin_workspace, head, branch):
        return None
    if is_ancestor(origin_workspace, head, base):
        return base, target     # _flatten_merges put them there
    persons = merge_trees(origin_workspace, head, base)
    if persons is None or persons.conflicts:
        return None
    start = commit_tree(origin_workspace, persons.tree, [head, base], SNAPSHOT_MESSAGE)
    whole = merge_trees(origin_workspace, start, target)
    if whole is None or whole.conflicts:
        return None
    return start, commit_tree(origin_workspace, whole.tree, [start, target], "The change to check")


def _replay_after(origin_workspace: str, head: str, branch: str, base: str,
                  verify: Callable[[str, list[str]], str | None] | None) -> tuple[str | None, str | None, list[str]]:
    """
    The commits on `branch` after `base` (a snapshot of the person's uncommitted files), replayed onto `head`
    without the snapshot, in a throwaway worktree: (the new tip, None, []) when they apply there and `verify` finds
    nothing wrong, else (None, why, the files in conflict with commits made to the origin branch since the snapshot).
    Without such files, it's the person's uncommitted ones the change needs. Nothing the person has is touched.
    """
    from modulus.core.resources.agent import Stopped

    def git(*args, cwd=origin_workspace):
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)

    def names(*args) -> set[str]:
        return set(git("diff", "--name-only", "--no-renames", "-z", *args, cwd=path).stdout.split("\0")) - {""}

    def pick(*commits: str) -> set[str] | None:
        """Cherry-pick `commits`: None when they apply, else the files in conflict, with nothing picked."""
        if git("-c", "user.name=modulus", "-c", "user.email=modulus@localhost", "cherry-pick", "--allow-empty",
               "--keep-redundant-commits", *commits, cwd=path).returncode == 0:
            return None
        conflicts = names("--diff-filter=U")
        git("cherry-pick", "--abort", cwd=path)
        return conflicts

    commits = git("rev-list", "--reverse", f"{base}..{branch}").stdout.split()
    if not commits:
        return head, None, []
    scratch = tempfile.mkdtemp(prefix="modulus-replay-")
    path = str(Path(scratch) / "tree")
    try:
        if git("worktree", "add", "--detach", path, head).returncode != 0:
            return None, "couldn't make a worktree to replay the change in", []
        conflicts = pick(*commits)
        if conflicts is not None:
            if len(commits) > 1:
                # Git stopped at the first commit that conflicts: the whole change as one shows the later ones' files
                whole = git("-c", "user.name=modulus", "-c", "user.email=modulus@localhost", "commit-tree",
                            f"{branch}^{{tree}}", "-p", base, "-m", "The whole change").stdout.strip()
                conflicts |= (pick(whole) if whole else None) or set()
            fork = git("rev-parse", "--verify", "-q", f"{base}^").stdout.strip()
            since = names(fork, head) if fork else set()
            # A file neither side changed under that name (one git renamed for the conflict) counts as the origin's:
            # settling that merges the origin branch in, after which only the person's files can be the reason
            theirs = conflicts - (names(fork, base) - since) if since else set()
            return None, "it changes files that only your uncommitted work has", sorted(theirs)
        tip = git("rev-parse", "HEAD", cwd=path).stdout.strip()
        if verify is not None:
            changed = [c for c in git("diff", "--name-only", head, tip, cwd=path).stdout.split("\n") if c]
            if len(commits) > 1:
                # `verify` compares with the first parent: the origin branch, not the change's own earlier commits
                made = git("-c", "user.name=modulus", "-c", "user.email=modulus@localhost", "commit-tree",
                           f"{tip}^{{tree}}", "-p", head, "-p", tip, "-m", "The change to check", cwd=path)
                git("checkout", "-q", "--detach", made.stdout.strip() or tip, cwd=path)
            try:
                problem = verify(path, changed)
            except Stopped:
                raise       # a check that didn't finish says nothing about whether the change needs those files
            except Exception as exc:
                problem = f"the check couldn't run: {exc}"
            if problem:
                # Said as what was seen, not as a cause: the copy also lacks what the checkout's tools rely on
                return None, f"{_CHECK_FAILED}: {problem}", []
        return tip, None, []
    finally:
        git("worktree", "remove", "--force", path)
        shutil.rmtree(scratch, ignore_errors=True)


# The subject git gives a merge commit (or a person merging by hand): not a description of the branch's work
_MERGE_SUBJECT = re.compile(r"Merge\b(.*\binto\b|( remote-tracking)? (branch|branches|commit|commits|tag|tags)\b)")
_TRAILER = re.compile(r"(Co-authored|Signed-off)-by: .+", re.IGNORECASE)


def _joined_message(messages: list[str]) -> str:
    """One commit message for several commits: the first one's, the other subjects listed, and everyone's trailers."""
    if len(messages) == 1:
        return messages[0]
    trailers = dict.fromkeys(line for message in messages for line in message.splitlines() if _TRAILER.fullmatch(line))
    first = "\n".join(line for line in messages[0].splitlines() if line not in trailers).strip()
    also = "Also:\n" + "\n".join(f"- {message.splitlines()[0]}" for message in messages[1:])
    return "\n\n".join(part for part in (first, also, "\n".join(trailers)) if part)


def _flatten_merges(origin_workspace: str, origin_branch: str, head: str, branch: str,
                    base: str | None) -> tuple[str | None, str, str | None]:
    """
    `branch` as one commit on `head` when it has merge commits (the origin branch merged into it): (base, tip, None)
    to land instead of the branch's own, or (base, branch, why) when it can't be. A branch without merge commits is
    returned as it is, and so is one that merged commits `head` doesn't have (origin/main ahead of the local main,
    another feature branch): as one commit it would copy them, and lose where they came from. Works in a throwaway
    worktree: nothing the person has is touched.

    With `base` (a snapshot of the person's uncommitted files) the snapshot is merged onto `head` too, and that is
    the base returned. Between the old snapshot and the branch's tip are the origin's own commits as well as the
    branch's work; between the two merged onto `head`, only the work.
    """
    def git(*args, cwd=origin_workspace, env=None):
        return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, env=env)

    new = [branch, f"^{head}", *([f"^{base}"] if base else [])]
    merges = git("rev-list", "--merges", "--parents", *new).stdout.splitlines()
    merged_in = {parent for line in merges for parent in line.split()[2:]}      # after the merge and its first parent
    if not merged_in or any(git("merge-base", "--is-ancestor", parent, head).returncode != 0 for parent in merged_in):
        return base, branch, None
    log = git("log", "--reverse", "--topo-order",
              "--format=%P%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%B%x1e", *new).stdout
    commits = [entry.strip("\n").split("\x1f") for entry in log.split("\x1e") if entry.strip()]
    # A merge commit with a message of its own holds work: the flow commits a merge left uncommitted that way
    work = [c for c in commits if len(c[0].split()) < 2 or not _MERGE_SUBJECT.match(c[6])]
    message = _joined_message([c[6].strip() or "(no message)" for c in work]) if work else f"Changes from {branch}"
    _, author, author_email, date, committer, committer_email, _ = (work or commits)[0]

    scratch = tempfile.mkdtemp(prefix="modulus-flatten-")
    path = str(Path(scratch) / "tree")

    def merged_tree(commit: str) -> tuple[str, str | None]:
        """The tree of `commit` merged onto `head`, or git's error."""
        git("reset", "-q", "--hard", head, cwd=path)
        merged = git("-c", "user.name=modulus", "-c", "user.email=modulus@localhost",
                     "merge", "--ff", "--squash", commit, cwd=path)
        if merged.returncode != 0:
            return "", (merged.stderr or merged.stdout).strip()
        return git("write-tree", cwd=path).stdout.strip(), None

    def commit_on(parent: str, tree: str, text: str) -> str:
        """`tree` committed on `parent` as the author of the work, or `parent` when it changes nothing."""
        if tree == git("rev-parse", f"{parent}^{{tree}}").stdout.strip():
            return parent
        env = {**os.environ, "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": author_email, "GIT_AUTHOR_DATE": date,
               "GIT_COMMITTER_NAME": committer, "GIT_COMMITTER_EMAIL": committer_email}
        made = git("commit-tree", tree, "-p", parent, "-m", text, env=env)
        if made.returncode != 0:
            raise RuntimeError(made.stderr.strip() or "git commit-tree failed")
        return made.stdout.strip()

    try:
        added = git("worktree", "add", "--detach", path, head)
        if added.returncode != 0:
            return base, branch, (f"Could not make a worktree to replay {branch} in: {added.stderr.strip()}. "
                                  f"Kept branch {branch}.")
        tree, error = merged_tree(branch)
        if error:
            return base, branch, f"Merge conflict merging {branch} into {origin_branch}: {error}. Kept branch {branch}."
        start = head
        if base:
            snapshot_tree, error = merged_tree(base)
            if error:
                return base, branch, (f"The change needs your uncommitted files, and they conflict with commits made "
                                      f"to {origin_branch} since: {error}. Kept branch {branch}.")
            start = commit_on(head, snapshot_tree, SNAPSHOT_MESSAGE)
        return (start if base else None), commit_on(start, tree, message), None
    except RuntimeError as exc:
        return base, branch, f"Could not replay {branch} as one commit: {exc}. Kept branch {branch}."
    finally:
        git("worktree", "remove", "--force", path)
        shutil.rmtree(scratch, ignore_errors=True)


def _apply_to_working_tree(origin_workspace: str, branch: str, base: str) -> str | None:
    """Apply the change on `branch` after `base` to the person's working tree, uncommitted: git's error, or None."""
    diff = subprocess.run(["git", "-C", origin_workspace, "diff", "--binary", base, branch], capture_output=True)
    if diff.returncode != 0:
        return diff.stderr.decode(errors="replace").strip() or "git diff failed"
    if not diff.stdout.strip():
        return None
    applied = subprocess.run(["git", "-C", origin_workspace, "apply", "--whitespace=nowarn", "-"],
                             input=diff.stdout, capture_output=True)
    return None if applied.returncode == 0 else (applied.stderr.decode(errors="replace").strip() or "git apply failed")


def apply_flow_branch(origin_workspace: str, origin_branch: str, branch: str,
                      base: str | None = None) -> tuple[list[str], str | None]:
    """
    Apply the work on `branch` to the person's working tree, uncommitted, for a request that says not to commit: (the
    files it changes, None), or ([], why it couldn't) with nothing changed. Only the branch's own work: not the
    snapshot it started from (`base`), and not what it merged from the origin branch, which the checkout already has.
    """
    def git(*args):
        return subprocess.run(["git", "-C", origin_workspace, *args], capture_output=True, text=True)

    with _git_merge_lock(origin_workspace):
        head = git("rev-parse", "HEAD").stdout.strip()
        start, target, problem = _flatten_merges(origin_workspace, origin_branch, head, branch, base)
        if problem:
            return [], problem.removesuffix(f". Kept branch {branch}.")
        start = start or git("merge-base", head, target).stdout.strip() or head
        files = git("diff", "--name-only", "-z", start, target).stdout.split("\0")
        error = _apply_to_working_tree(origin_workspace, target, start)
    return ([], error) if error else ([name for name in files if name], None)


def _snapshot_on(origin_workspace: str, origin_head: str, branch: str) -> str | None:
    """The snapshot commit (see _snapshot_commit) among `branch`'s commits not on the origin, if there is one."""
    out = subprocess.run(["git", "-C", origin_workspace, "log", "--format=%H %s", f"{origin_head}..{branch}"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        return None
    for line in reversed(out.stdout.splitlines()):
        sha, _, subject = line.partition(" ")
        if subject == SNAPSHOT_MESSAGE:
            return sha
    return None


def _git_until_stopped(folder: str, *args: str, stopped: Callable[[], bool] | None) -> subprocess.CompletedProcess[str]:
    """Run git in `folder`; when `stopped()` turns true, end it and what it started (a hook), and raise Stopped."""
    from modulus.core.resources.agent import Stopped

    command = ["git", "-C", folder, *args]
    if stopped is None:
        return subprocess.run(command, capture_output=True, text=True)
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True)
    while True:
        try:
            out, err = process.communicate(timeout=0.1)
            return subprocess.CompletedProcess(command, process.returncode, out, err)
        except subprocess.TimeoutExpired:
            if stopped():
                break
    # Asked to end first: git then removes its lock files, which a kill would leave in the person's repository
    for how in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, how)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.communicate(timeout=5)
            break
        except subprocess.TimeoutExpired:
            continue
    raise Stopped()


def _new_files(origin_workspace: str, head: str, target: str) -> list[Path]:
    """The files merging `target` onto `head` creates in the checkout (not ones already there, which git ignores)."""
    added = subprocess.run(["git", "-C", origin_workspace, "diff", "--name-only", "--no-renames", "--diff-filter=A",
                            "-z", f"{head}...{target}"], capture_output=True)
    paths = [Path(origin_workspace) / os.fsdecode(name) for name in added.stdout.split(b"\0") if name]
    return [path for path in paths if not os.path.lexists(path)]


def _put_back(origin_workspace: str, head: str, new_files: list[Path], stashed: bool) -> str | None:
    """
    Undo a merge stopped partway: the checkout's branch and files as they were at `head`, without the files the
    merge had written (`new_files`), and the person's uncommitted work back out of the stash, staged files staged.
    Returns what the person has to know when that work couldn't be put back, or None.
    """
    reset = git(origin_workspace, "reset", "-q", "--hard", head)
    for path in new_files:
        # A merge ended before it wrote the index leaves its new files behind as untracked ones
        if path.is_symlink() or path.is_file():
            path.unlink(missing_ok=True)
        for folder in path.parents:
            if folder == Path(origin_workspace) or not folder.is_dir() or any(folder.iterdir()):
                break
            try:
                folder.rmdir()
            except OSError:
                if not any(folder.iterdir()):    # else something was just written there, and it stays
                    raise
    if stashed and all(git(origin_workspace, "stash", "pop", *index).returncode != 0 for index in (["--index"], [])):
        return (f"Your uncommitted edits in {origin_workspace} couldn't be put back: they're in `git stash list`, as "
                f"stash@{{0}}.")
    if reset.returncode != 0:
        return f"Putting {origin_workspace} back to {head[:10]} failed: {reset.stderr.strip()}"
    return None


def merge_flow_branch(
    origin_workspace: str,
    origin_branch: str,
    branch: str,
    worktree: str | None = None,
    delete_branch: bool = True,
    verify: Callable[[str, list[str]], str | None] | None = None,
    base: str | None = None,
    stopped: Callable[[], bool] | None = None,
    on_landed: Callable[[str], None] | None = None,
    verify_rest: Callable[[str, list[str]], str | None] | None = None,
) -> tuple[bool, str]:
    """
    Safely merge an isolated flow branch back into `origin_branch` in `origin_workspace`.

    Acquires a cross-process lock so concurrent sessions and /parallel tasks don't race on
    .git/index.lock. If `origin_workspace` has uncommitted changes, temporarily stashes them
    around the merge and restores them afterwards; if the stash pop or merge conflicts, rolls
    back cleanly and leaves `branch` intact for manual resolution. When `delete_branch` is True,
    deletes `branch` after a successful merge. When `verify(origin_workspace, changed_files)` is given
    and the origin branch moved since `branch` forked from it, it runs on the merged result in a
    scratch worktree first; if it returns a problem, nothing is merged and `branch` is kept.
    `verify_rest`, for a caller whose own check left something to the merge, does the same for a change that would land
    without `verify` having passed: the origin branch did not move, or the change is applied uncommitted (see below).
    Without it such a change lands as it was checked.

    With `base` (the branch started from a snapshot of the person's uncommitted files, see _flow_worktree), only
    the work after it lands. Replayed onto the origin branch without the snapshot, and passing `verify` there, it
    is merged like any change; when it needs those files, it's applied to the person's working tree, uncommitted,
    for them to commit with their own work. A change that fails `verify` there needs them only if it passes with them:
    when the origin branch moved, `verify` runs on all three together to tell. When the change conflicts with commits
    made to the origin branch since, that is reported as a merge conflict and the working tree is left alone, whether or
    not it needs those files too.

    A branch the origin branch was merged into lands as one commit holding its net change, see _flatten_merges; any
    other keeps its own commits.

    When `stopped()` turns true (the request was stopped, or the merge ran out of time) before the change has landed,
    it raises Stopped with nothing merged: `branch` is kept, and the checkout is put back as it was, even when the
    merge had begun there. The exception's message then says what couldn't be put back, if anything. A `verify` that
    raises Stopped ends it the same way.

    `on_landed` is given the commit at the origin branch's tip once the change is merged there; it isn't called for a
    change applied to the working tree uncommitted.
    """
    from modulus.core.resources.agent import Stopped
    from modulus.core.resources.human import clocks_paused

    def end_if_stopped() -> None:
        if stopped is not None and stopped():
            raise Stopped()

    with _git_merge_lock(origin_workspace, stopped):
        end_if_stopped()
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

        if not base and pre_merge_head:
            # A flow started from a snapshot of the person's uncommitted files carries it as a commit. Callers that
            # don't pass `base` (a home project's code from an older Modulus) would merge that snapshot into their
            # branch, committing their uncommitted and untracked files: find it here instead
            base = _snapshot_on(origin_workspace, pre_merge_head, branch)
        if pre_merge_head and already_on(origin_workspace, pre_merge_head, branch, base):
            if delete_branch:
                if worktree:
                    subprocess.run(["git", "-C", worktree, "checkout", "--detach"], capture_output=True)
                subprocess.run(["git", "-C", origin_workspace, "branch", "-D", branch], capture_output=True)
            if on_landed is not None:
                on_landed(pre_merge_head)
            return (True, f"Everything on {branch} is already on {origin_branch}: there was nothing left to merge.")
        target = branch
        if pre_merge_head:
            base, target, problem = _flatten_merges(origin_workspace, origin_branch, pre_merge_head, branch, base)
            if problem:
                return (False, problem)
        if base and pre_merge_head:
            tip, why, conflicts = _replay_after(origin_workspace, pre_merge_head, target, base, verify)
            if conflicts:
                return (False, f"Merge conflict merging {branch} into {origin_branch}: commits made to {origin_branch} "
                               f"since conflict with the change in {', '.join(conflicts)}. {origin_branch} was not "
                               f"touched. Kept branch {branch}: merge {origin_branch} into it, settle the conflict, "
                               f"and report again.")
            if tip is None:
                files = subprocess.run(["git", "-C", origin_workspace, "diff", "--name-only", base, target],
                                       capture_output=True, text=True).stdout.split()
                end_if_stopped()
                # The check may have failed for what the origin branch got since, not for want of those files
                moved = (_on_moved_origin(origin_workspace, pre_merge_head, branch, base, target)
                         if verify is not None and str(why).startswith(_CHECK_FAILED) else None)
                if moved is not None and verify is not None:
                    problem = _check_applied_result(origin_workspace, *moved, verify)
                    if problem:
                        return (False, f"{origin_branch} moved since {branch} was checked, and the merged result fails, "
                                       f"with your uncommitted files and without them: {problem}\n{origin_branch} was "
                                       f"not touched. Kept branch {branch}: merge {origin_branch} into it, fix the "
                                       f"problem, and report again.")
                    end_if_stopped()
                elif verify_rest is not None:
                    problem = _check_applied_result(origin_workspace, base, target, verify_rest)
                    if problem:
                        return (False, f"The change, with your uncommitted files (it needs them: {why}), fails its "
                                       f"check: {problem}\nNothing was applied. Kept branch {branch}: fix the "
                                       f"problem, and report again.")
                    end_if_stopped()
                # Git applies all of it or nothing: past this point it lands, whatever the time
                with clocks_paused():
                    error = _apply_to_working_tree(origin_workspace, target, base)
                if error:
                    return (False, f"The change needs your uncommitted files ({why}), and applying it to your "
                                   f"working tree failed: {error}. Kept branch {branch}.")
                if delete_branch:
                    if worktree:
                        subprocess.run(["git", "-C", worktree, "checkout", "--detach"], capture_output=True)
                    subprocess.run(["git", "-C", origin_workspace, "branch", "-D", branch], capture_output=True)
                names = ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else "")
                return (True, f"Applied the change to your working tree, uncommitted ({names}): {why}. Commit it "
                              f"with your own uncommitted work when you're ready.")
            target = tip
        elif (verify is not None or verify_rest is not None) and pre_merge_head:
            problem = _check_merged_result(origin_workspace, pre_merge_head, branch, verify, verify_rest)
            moved = subprocess.run(
                ["git", "-C", origin_workspace, "merge-base", "--is-ancestor", pre_merge_head, branch],
                capture_output=True,
            ).returncode != 0
            if problem and not moved:
                return (
                    False,
                    f"{branch} merged into {origin_branch} fails: {problem}\n{origin_branch} was not touched. "
                    f"Kept branch {branch}: fix the problem, and report again.",
                )
            if problem:
                return (
                    False,
                    f"{origin_branch} moved since {branch} was checked, and the merged result fails: "
                    f"{problem}\n{origin_branch} was not touched. Kept branch {branch}: merge "
                    f"{origin_branch} into it, fix the problem, and report again.",
                )

        end_if_stopped()
        new_files = _new_files(origin_workspace, pre_merge_head, target) if stopped is not None else []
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
            with clocks_paused():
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

        try:
            end_if_stopped()
            merge = _git_until_stopped(origin_workspace, "merge", "--no-edit", target, stopped=stopped)
            if merge.returncode == 0:
                end_if_stopped()
        except Stopped:
            with clocks_paused():
                lost = _put_back(origin_workspace, pre_merge_head, new_files, stashed)
            raise (Stopped(lost) if lost else Stopped()) from None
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
            # The change has landed: a time limit can't end it here, with the person's own work still in the stash
            with clocks_paused():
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

        run = _FLOW_RUN.get()
        landed = subprocess.run(["git", "-C", origin_workspace, "rev-parse", "HEAD"], capture_output=True, text=True)
        if on_landed is not None and landed.returncode == 0:
            on_landed(landed.stdout.strip())
        if run is not None and landed.returncode == 0:
            # What the run's check was about: /pr shows it only for a branch that has this commit
            run.set(merged_commit=landed.stdout.strip())

        if delete_branch:
            if worktree:
                subprocess.run(["git", "-C", worktree, "checkout", "--detach"], capture_output=True)
            # A replayed change has other commits than the branch's: git can't see the branch is merged
            subprocess.run(["git", "-C", origin_workspace, "branch", "-D" if target != branch else "-d", branch],
                           capture_output=True)
            return (True, f"Merged {branch} into {origin_branch} and deleted {branch}.")
        return (True, f"Merged {branch} into {origin_branch}.")


# Set while a flow runs in its own worktree: a flow it runs as a node works in the same one
_IN_FLOW_WORKTREE: ContextVar[bool] = ContextVar("modulus_in_flow_worktree", default=False)
# The record of the run whose flow worktree this is, for merge_flow_branch to note the commit it landed
_FLOW_RUN: ContextVar[Any] = ContextVar("modulus_flow_run", default=None)


class FlowWorktree:
    """The worktree a flow runs in, which one of its steps can take over for work that goes on after the request."""

    def __init__(self, path: str, origin: str, origin_branch: str, base: str | None, run: Any):
        self.path = path
        self._origin, self._origin_branch, self._base, self._run = origin, origin_branch, base, run
        self.handed_over = False
        # Set once the flow is done with a worktree that was handed over
        self.released = threading.Event()

    def hand_over(self) -> None:
        """From here on the flow leaves the folder and its branch alone when it ends: whoever took it removes it."""
        self.handed_over = True

    @contextmanager
    def entered(self):
        """Work in it as the flow did, on a thread that has none of the flow's context."""
        from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE

        values: list[tuple[ContextVar[Any], Any]] = [
            (WORKSPACE_OVERRIDE, self.path), (ORIGIN_WORKSPACE, self._origin), (ORIGIN_BRANCH, self._origin_branch),
            (ORIGIN_BASE, self._base), (_FLOW_RUN, self._run)]
        tokens = [(var, var.set(value)) for var, value in values]
        try:
            yield
        finally:
            for var, token in reversed(tokens):
                var.reset(token)


_FLOW_WORKTREE: ContextVar[FlowWorktree | None] = ContextVar("modulus_flow_worktree", default=None)


def current_flow_worktree() -> FlowWorktree | None:
    """The worktree of the isolated flow running here, or None outside one."""
    return _FLOW_WORKTREE.get()


# Set while an isolated flow runs nodes that don't need its worktree (isolation = "none") in the person's checkout
_READ_ONLY_CHECKOUT: ContextVar[bool] = ContextVar("modulus_read_only_checkout", default=False)


def in_read_only_checkout() -> bool:
    """Whether tools work in the person's own checkout for a flow that isolates its changes, so must not change it."""
    return _READ_ONLY_CHECKOUT.get()


@contextmanager
def _read_only_checkout(checkpoint=None):
    """
    Run the nodes of an isolated flow that don't need its worktree in the person's checkout, read-only. They work
    from the repository's root, as they would in the worktree, wherever in it Modulus was started.
    """
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE

    if checkpoint is not None:
        # A run that ends without a worktree spent nothing on one; making one replaces this
        checkpoint.record.data.setdefault("worktree_seconds", {"total": 0.0, "snapshot": 0.0})
    base = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()
    top = subprocess.run(["git", "-C", base, "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    tok_ws = WORKSPACE_OVERRIDE.set(top.stdout.strip() if top.returncode == 0 else WORKSPACE_OVERRIDE.get())
    tok_read = _READ_ONLY_CHECKOUT.set(True)
    try:
        yield
    finally:
        _READ_ONLY_CHECKOUT.reset(tok_read)
        WORKSPACE_OVERRIDE.reset(tok_ws)


def in_flow_worktree() -> bool:
    """Whether the current run is already inside a flow's worktree (see _flow_worktree)."""
    return _IN_FLOW_WORKTREE.get()


def uncommitted_files(repo_root: str) -> list[str]:
    """The files changed or new in the checkout at `repo_root`, which no commit has."""
    status = subprocess.run(["git", "-C", repo_root, "status", "--porcelain"], capture_output=True, text=True)
    return [line[3:] for line in status.stdout.splitlines()] if status.returncode == 0 else []


def included(files: list[str]) -> str:
    """What a worktree made from a snapshot of the person's checkout holds, and where a change on them lands."""
    count = f"{len(files)} uncommitted file{'' if len(files) == 1 else 's'}"
    names = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
    return (f"the worktree includes your {count} as they are ({names}). A change that needs them is applied to "
            f"your working tree, uncommitted; one that doesn't is committed without them")


def has_work(info: dict) -> bool:
    """Whether a kept worktree, for a new request in this workspace, has work the origin branch doesn't."""
    from modulus.core.resources.agent import WORKSPACE_OVERRIDE

    def git(folder, *args) -> str | None:
        done = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True)
        return done.stdout.strip() if done.returncode == 0 else None
    root, branch, path = info.get("repo_root"), info.get("branch"), info.get("path")
    if not root or not branch or not os.path.isdir(root):
        return False
    here = git(WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd(), "rev-parse", "--show-toplevel")
    origin = info.get("origin_branch") or "HEAD"
    # On another branch now: the work would be merged into the one it started from, behind the person's back
    if here != root or (origin != "HEAD" and git(root, "rev-parse", "--abbrev-ref", "HEAD") != origin):
        return False
    # From a snapshot of the person's checkout, the snapshot itself isn't work
    ahead = git(root, "rev-list", "--count", f"{info.get('base') or origin}..refs/heads/{branch}")
    if ahead is None:
        return False
    return ahead != "0" or bool(path and os.path.isdir(path) and git(path, "status", "--porcelain"))


def _commit_leftovers(wt_dir: str, branch: str, message: str) -> str | None:
    """Commit every changed and new file in a flow's worktree to its branch: git's error if that failed, or None."""
    # If merge_flow_branch(..., delete_branch=True) detached HEAD, reattach to `branch`
    # before committing so dirty files are not orphaned on a detached HEAD.
    head_ref = subprocess.run(["git", "-C", wt_dir, "symbolic-ref", "--short", "-q", "HEAD"],
                              capture_output=True, text=True)
    if head_ref.returncode != 0 or head_ref.stdout.strip() != branch:
        subprocess.run(["git", "-C", wt_dir, "checkout", "-B", branch], capture_output=True)
    subprocess.run(["git", "-C", wt_dir, "add", "-A"], capture_output=True)
    commit = subprocess.run(["git", "-C", wt_dir, "commit", "--no-verify", "-m", message],
                            capture_output=True, text=True)
    if commit.returncode != 0:
        commit = subprocess.run(["git", "-C", wt_dir, "-c", "user.name=Modulus", "-c", "user.email=modulus@local",
                                 "commit", "--no-verify", "-m", message], capture_output=True, text=True)
    return None if commit.returncode == 0 else commit.stderr.strip() or commit.stdout.strip() or "git commit --trailer 'Co-authored-by: Modulus <modulus@flybyrobotics.com>' failed"


def _last_touched(path: str) -> float:
    """When anything in a worktree last changed: its folder, its own git files (HEAD, index), or a file in it."""
    newest = 0.0
    git_dir = subprocess.run(["git", "-C", path, "rev-parse", "--absolute-git-dir"], capture_output=True, text=True)
    places = [path] + ([os.path.join(git_dir.stdout.strip(), n) for n in ("HEAD", "index", "logs/HEAD")]
                       if git_dir.returncode == 0 else [])
    for place in places:
        try:
            newest = max(newest, os.path.getmtime(place))
        except OSError:
            pass
    for folder, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", ".venv", "__pycache__")]
        for name in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(folder, name)))
            except OSError:
                pass
    return newest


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
    import fcntl

    place = _in_use_file(path)
    if place is None:
        return None
    try:
        held = open(place, "ab")
    except OSError:
        return None
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB if only_if_free else fcntl.LOCK_SH)
    except OSError:
        held.close()
        return None
    return held


@contextmanager
def _repo_lock(repo_root: str, name: str, how: int):
    """
    Hold the lock file `name` in the repository's git folder, across processes and threads; `how` is flock's. Yields
    whether it's held: not when LOCK_NB was given and another has it, or when the file can't be opened.
    """
    import fcntl

    common = git(repo_root, "rev-parse", "--git-common-dir").stdout.strip()
    held = None
    try:
        held = open(Path(repo_root) / (common or ".git") / name, "ab")
        fcntl.flock(held, how)
        locked = True
    except OSError:
        locked = False
    try:
        yield locked
    finally:
        if held is not None:
            held.close()


def _making_worktree(repo_root: str):
    """
    Keep tidying from deleting a branch while `git worktree add` runs: git makes or looks up the branch first, and
    protects it from deletion only once the worktree is there. Others can make worktrees at the same time.
    """
    import fcntl

    return _repo_lock(repo_root, _BRANCHES_LOCK, fcntl.LOCK_SH)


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


class _Landed:
    """
    Whether commits' work is proved to be on the origin branch: at one of its commits, everything the work changes was
    there (see already_on). Later commits may have changed the same lines again; the work is in its history all the same.

    What wasn't there is remembered in the repository's git folder, with the files it changes, until its tip moves or the
    origin branch gets a commit to one of them. Looking takes TIDY_SECONDS at most: the ones looked at longest ago go
    first.
    """

    def __init__(self, repo_root: str, origin_branch: str):
        self._repo = repo_root
        self.origin = git(repo_root, "rev-parse", "--verify", "-q", f"refs/heads/{origin_branch}^{{commit}}").stdout.strip()
        self._until = time.monotonic() + TIDY_SECONDS
        common = git(repo_root, "rev-parse", "--git-common-dir").stdout.strip()
        self._file = Path(repo_root) / (common or ".git") / _NOT_LANDED
        try:
            known = json.loads(self._file.read_text())
        except (OSError, ValueError):
            known = {}
        # By tip: the origin branch's then, when that was, and the files
        self._known: dict[str, tuple[str, float, list[str]]] = {}
        for tip, seen in known.items() if isinstance(known, dict) else ():
            if isinstance(seen, list) and [type(part) for part in seen] == [str, float, list]:
                self._known[tip] = (seen[0], seen[1], seen[2])
        self._asked: dict[str, tuple[str, float, list[str]]] = {}
        self._log: list[tuple[str, set[str]]] | None = None

    def last_looked(self, tip: str) -> float:
        return self._known[tip][1] if tip in self._known else 0.0

    def _since(self, commit: str) -> list[tuple[str, set[str]]] | None:
        """The origin branch's commits after `commit`, newest first, with the files each changed; None if it's too far."""
        if self._log is None:
            # A merge counts as what it brought to the origin branch
            log = git(self._repo, "log", "--first-parent", "-m", "--no-renames", "--name-only", "--format=%x1e%H",
                      f"-n{LANDED_WITHIN_COMMITS}", self.origin).stdout
            entries = [entry.splitlines() for entry in log.split("\x1e") if entry.strip()]
            self._log = [(lines[0], {name for name in lines[1:] if name}) for lines in entries]
        found = next((n for n, (sha, _) in enumerate(self._log) if sha == commit), None)
        return None if found is None else self._log[:found]

    def __call__(self, folder: str, ref: str, tip: str) -> bool:
        """`ref`, at commit `tip`, is a branch, or HEAD in the worktree `folder`: its reflog tells the snapshot."""
        if not self.origin:
            return False
        if tip in self._known:
            then, when, files = self._asked[tip] = self._known[tip]
            if then == self.origin:
                return False
            if time.monotonic() > self._until:
                return False
            since = self._since(then)
            if since is not None and not any(names & set(files) for _, names in since):
                self._asked[tip] = (self.origin, when, files)
                return False
        if time.monotonic() > self._until:
            return False
        if is_ancestor(self._repo, tip, self.origin):
            return True
        landed, files = self._look(folder, ref, tip)
        if not landed:
            self._asked[tip] = (self.origin, time.time(), sorted(files))
        return landed

    def _look(self, folder: str, ref: str, tip: str) -> tuple[bool, set[str]]:
        """Whether it landed, and the files it changes."""
        base = _snapshot_at_start(folder, ref)
        try:
            start = work_start(self._repo, self.origin, base, tip)
        except RuntimeError:
            return False, set()
        # Commits that come to nothing together (work taken back, or given up for the origin branch's in a conflict)
        # change no file: that isn't work that landed
        files = set(git(self._repo, "diff", "--name-only", "--no-renames", start, tip).stdout.splitlines())
        since = self._since(git(self._repo, "merge-base", self.origin, start).stdout.strip())
        if not files or since is None:
            return False, files
        # It can only have landed by a commit after which each of its files was changed since it began
        untouched, tries = set(files), []
        for commit, names in reversed(since):
            untouched -= names
            if not untouched and names & files:
                tries.append((not files <= names, len(tries), commit))      # one that has all of them first
        return any(already_on(self._repo, commit, tip, base) for _, _, commit in sorted(tries)[:LANDED_TRIES]), files

    def save(self) -> None:
        """Remember what was asked about, and forget tips that are gone."""
        if self._asked == self._known:
            return
        scratch = self._file.with_name(f"{_NOT_LANDED}.{secrets.token_hex(4)}")
        try:
            scratch.write_text(json.dumps(self._asked))
            os.replace(scratch, self._file)
        except OSError:
            scratch.unlink(missing_ok=True)


class _Runs:
    """The runs that name a worktree or a branch as theirs. Their files are read once, when first asked about."""

    def __init__(self, stores: Iterable[Any]):
        self._stores = {str(getattr(store, "root", id(store))): store for store in stores if store is not None}
        # What each names, its status, and whether it says which commit is the snapshot
        self._found: list[tuple[set[str], str, bool]] | None = None
        self._unreadable = False

    def _read(self) -> list[tuple[set[str], str, bool]]:
        from modulus.core.runs import RunRecord

        found: list[tuple[set[str], str, bool]] = []
        for store in self._stores.values():
            try:
                names = [name for name in store.list("runs/") if name.endswith(".json")]
            except OSError:
                self._unreadable = True
                continue
            for name in names:
                try:
                    entry = store.get(name)
                    data = json.loads(entry.data) if entry is not None else None
                except OSError:
                    self._unreadable = True
                    continue
                except ValueError:      # nothing can resume it either
                    continue
                if not isinstance(data, dict):
                    continue
                for left in (data.get("worktree"), data.get("kept_branch")):
                    if isinstance(left, dict):
                        named = {str(left["branch"])} if left.get("branch") else set()
                        named |= {os.path.realpath(left["path"])} if left.get("path") else set()
                        found.append((named, RunRecord(name, data, store).status, bool(left.get("base"))))
        return found

    def _any(self, wanted: tuple[str, ...], uses: Callable[[str, bool], bool]) -> bool:
        if self._found is None:
            self._found = self._read()
        return self._unreadable or any(named & set(wanted) and uses(status, based) for named, status, based in self._found)

    def at_work_on(self, *wanted: str) -> bool:
        """Whether a run that hasn't ended names one of `wanted`. Yes when a run can't be read."""
        return self._any(wanted, lambda status, _: status in ("running", "waiting"))

    def can_go_on_from(self, snapshot_only: str) -> bool:
        """
        Whether a run can still use this branch, which has only its snapshot. One that isn't done can be resumed on it,
        for as long as its record is kept (KEEP_DAYS and KEEP_RUNS in runs.py). A done one's next request carries on
        only from work beyond the snapshot (has_work), unless the record doesn't say which commit that is.
        """
        return self._any((snapshot_only,), lambda status, based: status != "done" or not based)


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


def _detached_from(path: str) -> str | None:
    """The flow branch a worktree with a detached HEAD was on before, from its reflog; None if it wasn't on one."""
    for line in git(path, "log", "-g", "--format=%gs", "HEAD", "--").stdout.splitlines():
        left = re.match(r"checkout: moving from (\S+) to ", line)
        if left:
            return left[1] if _FLOW_BRANCH.fullmatch(left[1]) else None
    return None


def _remove_left_worktrees(repo_root: str, landed: _Landed, runs: _Runs, queued: set[str]) -> None:
    """
    Remove flow worktrees in the temporary folder with nothing uncommitted that no flow uses:
    - one whose work is on the origin branch, also with the detached HEAD a merge leaves
    - one on a branch that nothing has touched for IDLE_WORKTREE_SECONDS: a paused or failed run no one resumed. The
      branch is kept, with the run's work committed on it, and resuming the run makes a worktree from it again.
    One whose merge is queued stays, however long it waits, and so does a detached one whose work isn't proved landed.
    """
    temp = os.path.realpath(tempfile.gettempdir()) + os.sep
    # Untracked files count whatever the person's git is set to hide, and looking doesn't make a worktree seem used
    all_files = ["--no-optional-locks", "-c", "status.showUntrackedFiles=normal"]
    for tree in sorted(_worktrees(repo_root)[1:], key=lambda t: landed.last_looked(t.get("HEAD", ""))):
        path, tip, branch = tree["worktree"], tree.get("HEAD", ""), tree.get("branch")
        real = os.path.realpath(path)
        if not real.startswith(temp) or not os.path.basename(path).startswith("modulus-flow-") or real in queued:
            continue
        name = branch or _detached_from(path)
        if not name or not name.startswith("modulus/") or name in queued:
            continue
        place = _in_use_file(path)
        # Flows of an older Modulus don't mark the worktree they use: theirs has to be idle first
        marked = place is not None and place.exists()
        held = _hold_worktree(path, only_if_free=True) if marked else None
        if marked and held is None:
            continue
        try:
            # A branch without commits of its own is a request that has only begun, not one that landed
            done = ((not branch or bool(_FLOW_BRANCH.fullmatch(branch)) and not is_ancestor(repo_root, tip, landed.origin))
                    and landed(path, "HEAD", tip))
            if not done and not branch:
                continue
            if not (done and marked) and time.time() - _last_touched(path) < IDLE_WORKTREE_SECONDS:
                continue
            status = git(path, *all_files, "status", "--porcelain")
            if status.returncode != 0 or status.stdout.strip() or runs.at_work_on(real, name):
                continue
            if any(git(repo_root, "show-ref", "--verify", "-q", f"refs/modulus/update/{ref}").returncode == 0
                   for ref in (name, f"detached/{os.path.basename(path)}")):
                continue
            if git(path, "rev-parse", "HEAD").stdout.strip() == tip:
                git(repo_root, *all_files, "worktree", "remove", path)
        finally:
            if held is not None:
                held.close()


def tidy_flow_branches(repo_root: str, origin_branch: str, store: Any = None) -> list[str]:
    """
    Clear what earlier flows left behind, so it doesn't pile up: worktree registrations whose folder is gone (flow
    worktrees live in the temporary folder, which the system cleans), flow worktrees that landed or that are idle (see
    _remove_left_worktrees), and flow branches (see _FLOW_BRANCH) no worktree uses that
    - have nothing beyond `origin_branch`, or whose work is proved to be there in other commits (see already_on)
    - or have only the snapshot of the person's files they started from, for IDLE_WORKTREE_SECONDS, when no run can
      still go on from them. `store` is where this project's runs are; the home project's are looked at too.
    Any other branch is kept: it may be work to carry on. Returns the branches deleted.
    """
    import fcntl

    from modulus.core import merge_queue
    from modulus.core.machine_lock import machine_store

    git(repo_root, "worktree", "prune")
    queue = merge_queue.queued(repo_root)
    queued = {os.path.realpath(str(e.get("worktree"))) for e in queue} | {str(e.get("branch")) for e in queue}
    landed, runs = _Landed(repo_root, origin_branch), _Runs([store, machine_store()])
    _remove_left_worktrees(repo_root, landed, runs, queued)

    kept = {tree.get("branch") for tree in _worktrees(repo_root)} | queued | {origin_branch}
    kept |= set(git(repo_root, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/modulus/update").stdout.splitlines())
    listed = [line.split(" ", 3) for line in git(
        repo_root, "for-each-ref", "--format=%(refname:lstrip=2) %(objectname) %(committerdate:unix) %(contents:subject)",
        "refs/heads/modulus").stdout.splitlines()]
    merged = set(git(repo_root, "for-each-ref", f"--merged={origin_branch}", "--format=%(refname:lstrip=2)",
                     "refs/heads/modulus").stdout.splitlines())
    removed = []
    for name, tip, made, subject in sorted(listed, key=lambda b: landed.last_looked(b[1])):
        if name in kept or not _FLOW_BRANCH.fullmatch(name):
            continue
        ref = f"refs/heads/{name}"
        if name not in merged:
            if not landed.origin:       # on a detached HEAD there's no origin branch for the work to be on
                continue
            if subject == SNAPSHOT_MESSAGE and tip == _snapshot_at_start(repo_root, ref):
                if time.time() - int(made) < IDLE_WORKTREE_SECONDS or runs.can_go_on_from(name):
                    continue
            elif not landed(repo_root, ref, tip) or runs.at_work_on(name):
                continue
        with _repo_lock(repo_root, _BRANCHES_LOCK, fcntl.LOCK_EX) as alone:
            # A commit may have been made since it was listed. A worktree may have been too: git keeps its branch then
            if (alone and git(repo_root, "rev-parse", ref).stdout.strip() == tip
                    and git(repo_root, "branch", "-D", name).returncode == 0):
                removed.append(name)
    landed.save()
    return removed


_TIDY_THREAD = "modulus-tidy"


def _tidy_in_background(repo_root: str, origin_branch: str, store: Any = None) -> None:
    """
    Tidy up after earlier flows (see tidy_flow_branches) while this one goes on, unless another process already is.
    Nothing waits for it, and nothing is said when it fails or the process ends first: the next flow tidies again.
    """
    import fcntl

    def work() -> None:
        try:
            with _repo_lock(repo_root, _TIDY_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB) as mine:
                if mine:
                    tidy_flow_branches(repo_root, origin_branch, store)
        except Exception:
            pass
    threading.Thread(target=work, name=_TIDY_THREAD, daemon=True).start()


def wait_for_tidying(timeout: float | None = None) -> None:
    """Wait until this process isn't tidying any repository (for tests)."""
    for thread in threading.enumerate():
        if thread.name == _TIDY_THREAD:
            thread.join(timeout)


@contextmanager
def _flow_worktree(flow_name: str, checkpoint=None, on_event: Callable[[dict], None] | None = None):
    """
    Run a flow in its own git worktree and branch so concurrent flow runs (or multiple terminal
    instances) don't collide on the working tree. Subagents with isolation = "worktree" inherit
    WORKSPACE_OVERRIDE and automatically branch from this flow's branch.

    On exit, any uncommitted changes in the worktree are committed to the run branch so work is
    never lost (even on a normal give-up exit). When a run exits via exception (stopped, paused,
    or failed), the worktree and branch are kept so a subsequent resume reuses them. When a run
    finishes normally, the worktree directory is removed and the branch is deleted only if it has
    no unmerged commits relative to the origin branch; a kept branch stays on the run's record, so the
    session's next request carries on from it (see RunStore.carry_worktree).

    A worktree that a step handed over (FlowWorktree.hand_over) is left as it is, however the run ends, and isn't on
    its record any more: the session's next request starts in a new one.

    When the person's checkout has uncommitted or untracked files, a new worktree starts from a snapshot of it (a
    commit on top of HEAD, made without touching their index), so the agents see what the person sees. The
    snapshot is the run's `base`: merge_flow_branch lands only the work after it.

    `on_event` is told, as "warning" events, when the run starts on a kept branch and when the worktree includes
    the person's uncommitted files.

    The run's record keeps how long its first worktree took to be ready (`worktree_seconds`: the total, and in it
    the snapshot), for `modulus insights`. Tidying up after earlier flows isn't in it: that starts once the worktree is
    there, in the background.
    """
    started = time.monotonic()
    took = {"snapshot": 0.0}
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE

    repo_root = None
    origin_branch = "HEAD"
    branch = None
    wt_dir = None
    held: IO[bytes] | None = None
    snapshot: str | None = None
    snapshot_of: list[str] = []

    # Reuse an existing worktree/branch recorded on the checkpoint when resuming a run.
    saved_wt = checkpoint.record.data.get("worktree") if checkpoint is not None else None
    carried = isinstance(saved_wt, dict) and bool(saved_wt.get("carried"))
    if carried and not has_work(saved_wt or {}):
        saved_wt = None
    if isinstance(saved_wt, dict) and saved_wt.get("repo_root") and saved_wt.get("branch"):
        cand_root = saved_wt["repo_root"]
        cand_branch = saved_wt["branch"]
        cand_dir = saved_wt.get("path")
        cand_orig = saved_wt.get("origin_branch") or "HEAD"
        if cand_dir and os.path.isdir(cand_dir):
            held = _hold_worktree(cand_dir)     # first: a flow that starts now may be removing it
            cur_br = subprocess.run(
                ["git", "-C", cand_dir, "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True, text=True,
            )
            if cur_br.returncode == 0 and cur_br.stdout.strip() == cand_branch:
                repo_root, origin_branch, branch, wt_dir = cand_root, cand_orig, cand_branch, cand_dir
                snapshot = saved_wt.get("base")
            elif held is not None:
                held.close()
                held = None
        if wt_dir is None and os.path.isdir(cand_root):
            with _making_worktree(cand_root):
                has_br = subprocess.run(
                    ["git", "-C", cand_root, "rev-parse", "--verify", f"refs/heads/{cand_branch}"],
                    capture_output=True, text=True,
                )
                if has_br.returncode == 0:
                    subprocess.run(["git", "-C", cand_root, "worktree", "prune"], capture_output=True)
                    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", flow_name).strip("-") or "flow"
                    new_dir = tempfile.mkdtemp(prefix=f"modulus-flow-{safe_name}-")
                    add = subprocess.run(
                        ["git", "-C", cand_root, "worktree", "add", new_dir, cand_branch],
                        capture_output=True, text=True,
                    )
                    if add.returncode == 0:
                        repo_root, origin_branch, branch, wt_dir = cand_root, cand_orig, cand_branch, new_dir
                        snapshot = saved_wt.get("base")
                    else:
                        shutil.rmtree(new_dir, ignore_errors=True)

    carried = carried and wt_dir is not None
    made_new = wt_dir is None
    store = checkpoint.record.store if checkpoint is not None else None
    if wt_dir is None:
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
        start = "HEAD"
        snapshotting = time.monotonic()
        snapshot_of = uncommitted_files(repo_root)
        if snapshot_of:
            try:
                snapshot = start = _snapshot_working_tree(repo_root)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                snapshot_of = []
                print(f"[modulus] warning: couldn't include the uncommitted files in the worktree: {exc}",
                      file=sys.stderr)
        took["snapshot"] = time.monotonic() - snapshotting
        with _making_worktree(repo_root):
            add = subprocess.run(["git", "-C", repo_root, "worktree", "add", "-b", branch, wt_dir, start],
                                 capture_output=True, text=True)
        if add.returncode != 0:
            shutil.rmtree(wt_dir, ignore_errors=True)
            _tidy_in_background(repo_root, origin_branch, store)
            yield
            return

    if checkpoint is not None:
        left_in = saved_wt.get("path") if carried and isinstance(saved_wt, dict) else None
        if left_in:
            checkpoint.record.own_worktree(left_in)
        # The first only: a resumed run's worktree isn't part of how long the request took to start
        if not (checkpoint.record.data.get("worktree_seconds") or {}).get("total"):
            took["total"] = time.monotonic() - started
            checkpoint.record.data["worktree_seconds"] = {k: round(v, 3) for k, v in took.items()}
        checkpoint.record.set(worktree={
            "path": wt_dir,
            "branch": branch,
            "repo_root": repo_root,
            "origin_branch": origin_branch,
            **({"base": snapshot} if snapshot else {}),
        })

    assert repo_root is not None and branch is not None and wt_dir is not None
    if held is None:
        held = _hold_worktree(wt_dir)
    if made_new:
        _tidy_in_background(repo_root, origin_branch, store)
    if carried:
        # A killed request leaves files it never committed. As commits they're seen to be ahead of the origin
        # branch, so they're checked as part of this change instead of passing for what was there before it
        dirty = subprocess.run(["git", "-C", wt_dir, "status", "--porcelain"], capture_output=True, text=True)
        error = dirty.stderr.strip() or "git status failed" if dirty.returncode != 0 else None
        if dirty.stdout.strip():
            error = _commit_leftovers(wt_dir, branch, "modulus: uncommitted work of an earlier request")
        if error:
            if held is not None:
                held.close()
            raise RuntimeError(f"couldn't commit the work an earlier request left in {wt_dir} (branch {branch}), so "
                               f"it can't be checked: {error}. Fix that and send the message again, or start "
                               f"afresh with /new")
    if on_event is not None:
        if carried:
            on_event({"event": "warning", "flow": flow_name,
                      "text": f"carrying on from branch {branch}, where this conversation's last request left "
                              f"unmerged work (/new starts from {origin_branch})"})
        if snapshot_of:
            on_event({"event": "warning", "flow": flow_name, "text": included(snapshot_of)})
    tok_ws = WORKSPACE_OVERRIDE.set(wt_dir)
    tok_orig_ws = ORIGIN_WORKSPACE.set(repo_root)
    tok_orig_br = ORIGIN_BRANCH.set(origin_branch)
    tok_base = ORIGIN_BASE.set(snapshot)
    tok_run = _FLOW_RUN.set(checkpoint.record if checkpoint is not None else None)
    here = FlowWorktree(wt_dir, repo_root, origin_branch, snapshot, _FLOW_RUN.get())
    tok_here = _FLOW_WORKTREE.set(here)
    completed = False
    try:
        yield
        completed = True
    finally:
        WORKSPACE_OVERRIDE.reset(tok_ws)
        ORIGIN_WORKSPACE.reset(tok_orig_ws)
        ORIGIN_BRANCH.reset(tok_orig_br)
        ORIGIN_BASE.reset(tok_base)
        _FLOW_RUN.reset(tok_run)
        _FLOW_WORKTREE.reset(tok_here)
        preserved = False
        if here.handed_over:
            here.released.set()
            if checkpoint is not None:
                with checkpoint.record._lock:
                    checkpoint.record.data.pop("worktree", None)
                checkpoint.record.save()
        status = subprocess.run(
            ["git", "-C", wt_dir, "status", "--porcelain"],
            capture_output=True, text=True,
        )
        if status.returncode == 0 and status.stdout.strip() and not here.handed_over:
            run_id = checkpoint.record.id if checkpoint is not None else "unknown"
            if _commit_leftovers(wt_dir, branch, f"{LEFTOVER_MESSAGE} {run_id}") is None:
                preserved = True
                print(
                    f"[modulus] warning: preserved uncommitted work on branch {branch}",
                    file=sys.stderr,
                )
        if completed and not here.handed_over:
            kept: dict[str, str] | None = None
            subprocess.run(["git", "-C", repo_root, "worktree", "remove", "--force", wt_dir],
                           capture_output=True)
            shutil.rmtree(wt_dir, ignore_errors=True)
            # Clean up the branch only if it still exists and has no unmerged commits relative
            # to the origin branch (or HEAD).
            branch_exists = subprocess.run(
                ["git", "-C", repo_root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                capture_output=True,
            )
            if branch_exists.returncode == 0:
                # From a snapshot, only the work after it counts: the snapshot is the person's, and theirs to commit
                ref = snapshot or (origin_branch if origin_branch else "HEAD")
                ahead = subprocess.run(
                    ["git", "-C", repo_root, "rev-list", "--count", f"{ref}..{branch}"],
                    capture_output=True, text=True,
                )
                if ahead.returncode == 0 and ahead.stdout.strip() == "0":
                    subprocess.run(["git", "-C", repo_root, "branch", "-D", branch], capture_output=True)
                elif ahead.returncode == 0:
                    kept = {"branch": branch, "repo_root": repo_root, "origin_branch": origin_branch,
                            **({"base": snapshot} if snapshot else {})}
                if kept and not preserved:
                    print(
                        f"[modulus] warning: kept branch {branch} with unmerged commits",
                        file=sys.stderr,
                    )
            if checkpoint is not None:
                with checkpoint.record._lock:
                    checkpoint.record.data.pop("worktree", None)
                    if kept:
                        # Not under "worktree": another isolated flow of this run must not start on it
                        checkpoint.record.data["kept_branch"] = kept
                checkpoint.record.save()
        if held is not None:
            held.close()


def remove_worktree(wt_info: dict | None) -> None:
    """Remove a kept flow worktree directory (e.g. when a run is deleted or pruned)."""
    if not isinstance(wt_info, dict):
        return
    wt_dir = wt_info.get("path")
    repo_root = wt_info.get("repo_root")
    if wt_dir and os.path.isdir(wt_dir):
        if repo_root and os.path.isdir(repo_root):
            subprocess.run(
                ["git", "-C", repo_root, "worktree", "remove", "--force", wt_dir],
                capture_output=True,
            )
        shutil.rmtree(wt_dir, ignore_errors=True)
