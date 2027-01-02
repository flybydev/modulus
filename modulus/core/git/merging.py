# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Landing a flow's branch on the branch it came from, in the person's checkout, without losing what they have there."""

import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, Any

from modulus.core.git.branches import (
    CheckUnfinished,
    already_on,
    commit_tree,
    files_added,
    is_ancestor,
    joined_message,
    left_out,
    merge_trees,
    without_empty_commits,
    work_start,
)
from modulus.core.git.flow_worktree import FLOW_RUN
from modulus.core.git.run import git, git_bytes
from modulus.core.git.worktree import SNAPSHOT_MESSAGE
from modulus.core.resources.agent import Stopped
from modulus.core.resources.human import clocks_paused
from modulus.core.state.files import hold_file

# Who makes the commits and merges that never leave a throwaway worktree
_AS_MODULUS = ("-c", "user.name=modulus", "-c", "user.email=modulus@localhost")

_MERGE_THREAD_LOCK = threading.Lock()


@contextmanager
def git_merge_lock(repo_root: str, stopped: Callable[[], bool] | None = None):
    """
    Serialize merges into `repo_root` across both threads and separate OS processes. `stopped()` turning true ends the
    wait for it with Stopped.
    """
    common = git(repo_root, "rev-parse", "--git-common-dir")
    lock_dir = Path(common.stdout.strip()) if common.returncode == 0 else Path(repo_root) / ".git"
    if not lock_dir.is_absolute():
        lock_dir = Path(repo_root) / lock_dir
    lock_path = lock_dir / "modulus-merge.lock"

    def wait_for(take: Callable[[bool], Any]) -> Any:
        """
        What `take` got. `take(True)` waits by itself; `take(False)` only tries, so a stop is seen between two tries.
        """
        # Another merge can hold this for as long as it waits its turn to run the tests: that's not this one's time
        with clocks_paused():
            while not (taken := take(stopped is None)):
                if stopped is not None and stopped():
                    raise Stopped()
                time.sleep(0.1)
            return taken

    def hold(wait: bool) -> IO[bytes] | None:
        try:
            return hold_file(lock_path, wait=wait)
        except BlockingIOError:
            return None

    wait_for(lambda wait: _MERGE_THREAD_LOCK.acquire(blocking=wait))
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        with wait_for(hold):
            yield
    finally:
        _MERGE_THREAD_LOCK.release()


@contextmanager
def _scratch_worktree(origin_workspace: str, purpose: str, commit: str):
    """A throwaway worktree of `commit`: its folder, and git's error when it couldn't be made (else None)."""
    scratch = tempfile.mkdtemp(prefix=f"modulus-{purpose}-")
    path = str(Path(scratch) / "tree")
    try:
        added = git(origin_workspace, "worktree", "add", "--detach", path, commit)
        yield path, None if added.returncode == 0 else added.stderr.strip()
    finally:
        git(origin_workspace, "worktree", "remove", "--force", path)
        shutil.rmtree(scratch, ignore_errors=True)


def _problem_in(path: str, before: str, after: str, verify: Callable[[str, list[str]], str | None],
                what: str = "the check") -> str | None:
    """
    What `verify` finds wrong in the worktree `path` with the files changed from `before` to `after`, or None. One that
    was stopped or didn't finish says nothing about the change, so that goes on to the caller.
    """
    changed = git(path, "diff", "--name-only", before, after).stdout.split("\n")
    try:
        return verify(path, [name for name in changed if name])
    except (Stopped, CheckUnfinished):
        raise
    except Exception as exc:
        return f"{what} couldn't run: {exc}"


def _check_merged_result(origin_workspace: str, head: str, branch: str, verify, verify_rest=None) -> str | None:
    """
    Why `branch` merged onto `head` is broken, or None: `verify` says when the origin branch moved since `branch`
    forked, and `verify_rest`, if given, when it didn't. Runs in a throwaway worktree so the user's checkout is
    never touched while it runs. A merge that conflicts is left to the real merge to report.
    """
    unmoved = git(origin_workspace, "merge-base", head, branch).stdout.strip() == head
    if unmoved:
        verify = verify_rest
    if verify is None:
        return None
    with _scratch_worktree(origin_workspace, "merge-check", head) as (path, error):
        if error is not None:
            # With `verify_rest`, nobody ran everything on this change yet: it can't land unchecked
            return f"couldn't make a worktree to check it in: {error}" if verify_rest else None
        # A merge commit even where git could fast-forward: its first parent is the origin branch, for `verify` to
        # compare. Without the person's hooks: they're for the merge that lands
        merged = git(path, *_AS_MODULUS, "-c", f"core.hooksPath={os.devnull}", "merge", "--no-ff", "--no-edit", branch)
        if merged.returncode != 0:
            return f"couldn't merge it to check it: {(merged.stderr or merged.stdout).strip()}" if unmoved else None
        return _problem_in(path, head, "HEAD", verify, "the check of the merged result")


def _check_applied_result(origin_workspace: str, base: str, target: str, verify) -> str | None:
    """
    Why the change from `base` (with the person's uncommitted files) to `target` is broken, or None: `verify`, in a
    throwaway worktree of `target` as a commit on `base`, so that it compares with the person's files as they were.
    """
    made = git(origin_workspace, *_AS_MODULUS, "commit-tree", f"{target}^{{tree}}", "-p", base, "-m",
               "The change to check")
    if made.returncode != 0:
        return f"couldn't make a worktree to check it in: {made.stderr.strip()}"
    with _scratch_worktree(origin_workspace, "apply-check", made.stdout.strip()) as (path, error):
        if error is not None:
            return f"couldn't make a worktree to check it in: {error}"
        return _problem_in(path, base, target, verify)


# How replay_after starts its reason when the change applied, and then a check of it failed
_CHECK_FAILED = "a check failed on the change applied without your uncommitted files"


def _on_moved_origin(origin_workspace: str, head: str, branch: str, base: str, target: str) -> tuple[str, str] | None:
    """
    The person's files and then the change, as two commits on `head`, when the origin branch got commits that `branch`
    was checked without: `base` and `target` (see flatten_merges) merged onto it. None when it didn't, or when git can't
    merge them without a conflict.
    """
    if is_ancestor(origin_workspace, head, branch):
        return None
    if is_ancestor(origin_workspace, head, base):
        return base, target     # flatten_merges put them there
    persons = merge_trees(origin_workspace, head, base)
    if persons is None or persons.conflicts:
        return None
    start = commit_tree(origin_workspace, persons.tree, [head, base], SNAPSHOT_MESSAGE)
    whole = merge_trees(origin_workspace, start, target)
    if whole is None or whole.conflicts:
        return None
    return start, commit_tree(origin_workspace, whole.tree, [start, target], "The change to check")


def replay_after(origin_workspace: str, head: str, branch: str, base: str,
                 verify: Callable[[str, list[str]], str | None] | None) -> tuple[str | None, str | None, list[str]]:
    """
    The commits on `branch` after `base` (a snapshot of the person's uncommitted files), replayed onto `head`
    without the snapshot, in a throwaway worktree: (the new tip, None, []) when they apply there and `verify` finds
    nothing wrong, else (None, why, the files in conflict with commits made to the origin branch since the snapshot).
    Without such files, it's the person's uncommitted ones the change needs. Nothing the person has is touched.
    """
    def names(*args) -> set[str]:
        return set(git(path, "diff", "--name-only", "--no-renames", "-z", *args).stdout.split("\0")) - {""}

    def pick(*commits: str) -> set[str] | None:
        """Cherry-pick `commits`: None when they apply, else the files in conflict, with nothing picked."""
        if git(path, *_AS_MODULUS, "cherry-pick", "--allow-empty", "--keep-redundant-commits",
               *commits).returncode == 0:
            return None
        conflicts = names("--diff-filter=U")
        git(path, "cherry-pick", "--abort")
        return conflicts

    commits = git(origin_workspace, "rev-list", "--reverse", f"{base}..{branch}").stdout.split()
    if not commits:
        return head, None, []
    with _scratch_worktree(origin_workspace, "replay", head) as (path, error):
        if error is not None:
            return None, "couldn't make a worktree to replay the change in", []
        conflicts = pick(*commits)
        if conflicts is not None:
            if len(commits) > 1:
                # Git stopped at the first commit that conflicts: the whole change as one shows the later ones' files
                whole = git(origin_workspace, *_AS_MODULUS, "commit-tree", f"{branch}^{{tree}}", "-p", base, "-m",
                            "The whole change").stdout.strip()
                conflicts |= (pick(whole) if whole else None) or set()
            fork = git(origin_workspace, "rev-parse", "--verify", "-q", f"{base}^").stdout.strip()
            since = names(fork, head) if fork else set()
            # A file neither side changed under that name (one git renamed for the conflict) counts as the origin's:
            # settling that merges the origin branch in, after which only the person's files can be the reason
            theirs = conflicts - (names(fork, base) - since) if since else set()
            return None, "it changes files that only your uncommitted work has", sorted(theirs)
        tip = without_empty_commits(path, head)
        if verify is not None:
            if len(commits) > 1:
                # `verify` compares with the first parent: the origin branch, not the change's own earlier commits
                made = git(path, *_AS_MODULUS, "commit-tree", f"{tip}^{{tree}}", "-p", head, "-p", tip, "-m",
                           "The change to check")
                git(path, "checkout", "-q", "--detach", made.stdout.strip() or tip)
            problem = _problem_in(path, head, tip, verify)
            if problem:
                # Said as what was seen, not as a cause: the copy also lacks what the checkout's tools rely on
                return None, f"{_CHECK_FAILED}: {problem}", []
        return tip, None, []


# The subject git gives a merge commit (or a person merging by hand): not a description of the branch's work
_MERGE_SUBJECT = re.compile(r"Merge\b(.*\binto\b|( remote-tracking)? (branch|branches|commit|commits|tag|tags)\b)")


def flatten_merges(origin_workspace: str, origin_branch: str, head: str, branch: str,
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
    new = [branch, f"^{head}", *([f"^{base}"] if base else [])]
    merges = git(origin_workspace, "rev-list", "--merges", "--parents", *new).stdout.splitlines()
    merged_in = {parent for line in merges for parent in line.split()[2:]}      # after the merge and its first parent
    if not merged_in or not all(is_ancestor(origin_workspace, parent, head) for parent in merged_in):
        return base, branch, None
    log = git(origin_workspace, "log", "--reverse", "--topo-order",
              "--format=%P%x1f%an%x1f%ae%x1f%aI%x1f%cn%x1f%ce%x1f%B%x1e", *new).stdout
    commits = [entry.strip("\n").split("\x1f") for entry in log.split("\x1e") if entry.strip()]
    # A merge commit with a message of its own holds work: the flow commits a merge left uncommitted that way
    work = [c for c in commits if len(c[0].split()) < 2 or not _MERGE_SUBJECT.match(c[6])]
    message = joined_message([c[6].strip() or "(no message)" for c in work]) if work else f"Changes from {branch}"
    _, author, author_email, date, committer, committer_email, _ = (work or commits)[0]

    def merged_tree(commit: str) -> tuple[str, str | None]:
        """The tree of `commit` merged onto `head`, or git's error."""
        git(path, "reset", "-q", "--hard", head)
        merged = git(path, *_AS_MODULUS, "merge", "--ff", "--squash", commit)
        if merged.returncode != 0:
            return "", (merged.stderr or merged.stdout).strip()
        return git(path, "write-tree").stdout.strip(), None

    def commit_on(parent: str, tree: str, text: str) -> str:
        """`tree` committed on `parent` as the author of the work, or `parent` when it changes nothing."""
        if tree == git(origin_workspace, "rev-parse", f"{parent}^{{tree}}").stdout.strip():
            return parent
        env = {"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": author_email, "GIT_AUTHOR_DATE": date,
               "GIT_COMMITTER_NAME": committer, "GIT_COMMITTER_EMAIL": committer_email}
        made = git(origin_workspace, "commit-tree", tree, "-p", parent, "-m", text, env=env)
        if made.returncode != 0:
            raise RuntimeError(made.stderr.strip() or "git commit-tree failed")
        return made.stdout.strip()

    with _scratch_worktree(origin_workspace, "flatten", head) as (path, error):
        if error is not None:
            return base, branch, f"Could not make a worktree to replay {branch} in: {error}. Kept branch {branch}."
        tree, error = merged_tree(branch)
        if error:
            return base, branch, f"Merge conflict merging {branch} into {origin_branch}: {error}. Kept branch {branch}."
        try:
            start = head
            if base:
                snapshot_tree, error = merged_tree(base)
                if error:
                    return base, branch, (f"The change needs your uncommitted files, and they conflict with commits "
                                          f"made to {origin_branch} since: {error}. Kept branch {branch}.")
                start = commit_on(head, snapshot_tree, SNAPSHOT_MESSAGE)
            return (start if base else None), commit_on(start, tree, message), None
        except RuntimeError as exc:
            return base, branch, f"Could not replay {branch} as one commit: {exc}. Kept branch {branch}."


def _apply_to_working_tree(origin_workspace: str, branch: str, base: str) -> str | None:
    """Apply the change on `branch` after `base` to the person's working tree, uncommitted: git's error, or None."""
    diff = git_bytes(origin_workspace, "diff", "--binary", base, branch)
    if diff.returncode != 0:
        return diff.stderr.decode(errors="replace").strip() or "git diff failed"
    if not diff.stdout.strip():
        return None
    applied = git_bytes(origin_workspace, "apply", "--whitespace=nowarn", "-", input=diff.stdout)
    return None if applied.returncode == 0 else (applied.stderr.decode(errors="replace").strip() or "git apply failed")


def _keep_left_out(origin_workspace: str, head: str, landed: str, branch: str, base: str | None, into: str = "",
                   worktree: str | None = None, rename: bool = True) -> str:
    """
    What to say when the repository's merge settings (see left_out) kept part of `branch`'s change out of `landed`, or "".
    The branch is then kept: with `rename` under another name, as a flow's own is deleted when a request tidies up.
    """
    try:
        start = work_start(origin_workspace, head, base, branch)
    except RuntimeError:        # the change is in: nothing may end its merge now
        start = base or head
    dropped = left_out(origin_workspace, head, landed, start, branch, into)
    if not dropped:
        return ""
    kept = branch
    if rename:
        if worktree:
            git(worktree, "checkout", "--detach")
        kept = next((name for name in (f"{branch}-left-out{number}" for number in ("", *(f"-{n}" for n in range(2, 100))))
                     if git(origin_workspace, "branch", "-m", branch, name).returncode == 0), branch)
    here = f"git -C {shlex.quote(origin_workspace)}"
    diff = f"{here} diff --binary {start[:12]} {kept} -- {shlex.join(name for names in dropped.values() for name in names)}"
    return (f"This repository's merge settings left part of the change out: {', '.join(dropped)}. All of it is kept on "
            f"branch {kept}: `{diff}` shows it. To put it back, add `| {here} apply` to that, or do it by hand where the "
            f"file has other lines there now.")


def apply_flow_branch(origin_workspace: str, origin_branch: str, branch: str,
                      base: str | None = None) -> tuple[list[str], str | None, str]:
    """
    Apply the work on `branch` to the person's working tree, uncommitted, for a request that says not to commit: (the
    files it changes, None, what merge settings left out), or ([], why it couldn't, "") with nothing changed. Only the
    branch's own work: not the snapshot it started from (`base`), and not what it merged from the origin branch, which the
    checkout already has.
    """
    with git_merge_lock(origin_workspace):
        head = git(origin_workspace, "rev-parse", "HEAD").stdout.strip()
        start, target, problem = flatten_merges(origin_workspace, origin_branch, head, branch, base)
        if problem:
            return [], problem.removesuffix(f". Kept branch {branch}."), ""
        start = start or git(origin_workspace, "merge-base", head, target).stdout.strip() or head
        files = git(origin_workspace, "diff", "--name-only", "-z", start, target).stdout.split("\0")
        error = _apply_to_working_tree(origin_workspace, target, start)
        if error:
            return [], error, ""
        return [name for name in files if name], None, _keep_left_out(origin_workspace, start, target, branch, base)


def _snapshot_on(origin_workspace: str, origin_head: str, branch: str) -> str | None:
    """The snapshot commit (see snapshot_working_tree) among `branch`'s commits not on the origin, if there is one."""
    log = git(origin_workspace, "log", "--reverse", "--format=%H %s", f"{origin_head}..{branch}").stdout.splitlines()
    return next((line.split(" ")[0] for line in log if line.partition(" ")[2] == SNAPSHOT_MESSAGE), None)


def git_until_stopped(folder: str, *args: str, stopped: Callable[[], bool] | None) -> subprocess.CompletedProcess[str]:
    """Run git in `folder`; when `stopped()` turns true, end it and what it started (a hook), and raise Stopped."""
    if stopped is None:
        return git(folder, *args)
    command = ["git", "-C", folder, *args]
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, errors="surrogateescape", start_new_session=True)
    while True:
        try:
            out, err = process.communicate(timeout=0.1)
            return subprocess.CompletedProcess(command, process.returncode, out, err)
        except subprocess.TimeoutExpired:
            if stopped():
                break
    # Asked to end first: git then removes its lock files, which a kill would leave in the person's repository
    for how in (signal.SIGTERM, signal.SIGKILL):
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, how)
        with suppress(subprocess.TimeoutExpired):
            process.communicate(timeout=5)
            break
    raise Stopped()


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
    if stashed and not _pop(origin_workspace):
        return (f"Your uncommitted edits in {origin_workspace} couldn't be put back: they're in `git stash list`, as "
                f"stash@{{0}}.")
    if reset.returncode != 0:
        return f"Putting {origin_workspace} back to {head[:10]} failed: {reset.stderr.strip()}"
    return None


def _end_if_stopped(stopped: Callable[[], bool] | None) -> None:
    if stopped is not None and stopped():
        raise Stopped()


def _delete_branch(origin_workspace: str, branch: str, worktree: str | None, how: str = "-D") -> None:
    """Delete a branch that landed. Its worktree lets go of it first: git keeps a branch that's checked out."""
    if worktree:
        git(worktree, "checkout", "--detach")
    git(origin_workspace, "branch", how, branch)


def _apply_with_persons_files(origin_workspace: str, origin_branch: str, head: str, branch: str, base: str, target: str,
                              why: str | None, verify, verify_rest, stopped) -> tuple[bool, str]:
    """
    Apply a change that needs the person's uncommitted files (`why`) to their working tree, once it passes its check
    together with them: whether it was applied, and what to say.
    """
    files = git(origin_workspace, "diff", "--name-only", base, target).stdout.split()
    _end_if_stopped(stopped)
    # The check may have failed for what the origin branch got since, not for want of those files
    moved = (_on_moved_origin(origin_workspace, head, branch, base, target)
             if verify is not None and str(why).startswith(_CHECK_FAILED) else None)
    if moved is not None and verify is not None:
        problem = _check_applied_result(origin_workspace, *moved, verify)
        if problem:
            return False, (f"{origin_branch} moved since {branch} was checked, and the merged result fails, with your "
                           f"uncommitted files and without them: {problem}\n{origin_branch} was not touched. Kept "
                           f"branch {branch}: merge {origin_branch} into it, fix the problem, and report again.")
        _end_if_stopped(stopped)
    elif verify_rest is not None:
        problem = _check_applied_result(origin_workspace, base, target, verify_rest)
        if problem:
            return False, (f"The change, with your uncommitted files (it needs them: {why}), fails its check: "
                           f"{problem}\nNothing was applied. Kept branch {branch}: fix the problem, and report again.")
        _end_if_stopped(stopped)
    # Git applies all of it or nothing: past this point it lands, whatever the time
    with clocks_paused():
        error = _apply_to_working_tree(origin_workspace, target, base)
    if error:
        return False, (f"The change needs your uncommitted files ({why}), and applying it to your working tree failed: "
                       f"{error}. Kept branch {branch}.")
    names = ", ".join(files[:8]) + (f" and {len(files) - 8} more" if len(files) > 8 else "")
    return True, (f"Applied the change to your working tree, uncommitted ({names}): {why}. Commit it with your own "
                  f"uncommitted work when you're ready.")


def _stash(origin_workspace: str, branch: str) -> tuple[bool, str | None]:
    """Put the person's uncommitted work in git's stash: whether there was any, and git's error if that failed."""
    status = git(origin_workspace, "status", "--porcelain")
    if status.returncode != 0 or not status.stdout.strip():
        return False, None
    before = git(origin_workspace, "rev-parse", "--verify", "-q", "refs/stash").stdout.strip()
    with clocks_paused():
        stash = git(origin_workspace, "stash", "push", "--include-untracked", "-m", f"modulus-auto-stash-{branch}")
    if stash.returncode != 0:
        return False, (stash.stderr or stash.stdout).strip()
    after = git(origin_workspace, "rev-parse", "--verify", "-q", "refs/stash").stdout.strip()
    return bool(after and after != before), None


def _pop(origin_workspace: str) -> bool:
    """
    Take the person's work back out of the stash, staged files staged, and whether that worked. Where git can't stage them
    again they come back unstaged, unless one was staged in a version its file no longer has: only the stash has that one.
    """
    def differ(*commits: str) -> set[str]:
        return set(git(origin_workspace, "diff", "--name-only", "--no-renames", "-z", *commits).stdout.split("\0")) - {""}

    if git(origin_workspace, "stash", "pop", "--index").returncode == 0:
        return True
    if differ("stash@{0}^1", "stash@{0}^2") & differ("stash@{0}^2", "stash@{0}"):
        return False
    return git(origin_workspace, "stash", "pop").returncode == 0


def _pop_at(origin_workspace: str, head: str) -> bool:
    """As _pop, when what a merge or its hooks left in the checkout is in the way: with that taken back to `head` first."""
    if head:
        git(origin_workspace, "reset", "--hard", head)
    _clear_unpacked(origin_workspace)
    return _pop(origin_workspace)


def _clear_unpacked(origin_workspace: str) -> None:
    """
    Remove the untracked files a failed stash pop already unpacked, which are still in the stash: popping it again would
    end with "already exists, no checkout".
    """
    untracked = git_bytes(origin_workspace, "ls-tree", "-r", "-z", "--name-only", "stash@{0}^3")
    if untracked.returncode != 0:
        return
    root = Path(origin_workspace).resolve()
    for raw_name in filter(None, untracked.stdout.split(b"\x00")):
        name = Path(raw_name.decode("utf-8", errors="surrogateescape"))
        if name.is_absolute() or ".." in name.parts:
            continue
        path = root / name
        folder = path.parent.resolve()
        if folder != root and root not in folder.parents:
            continue
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            path.unlink(missing_ok=True)


def _unstash(origin_workspace: str, head: str, branch: str) -> str | None:
    """
    Put the person's work back after the merge. When it conflicts with the change, the merge is undone to `head` and why
    is returned; else None.
    """
    # The change has landed: a time limit can't end it here, with the person's own work still in the stash
    with clocks_paused():
        if _pop(origin_workspace):
            return None
    conflict = f"Uncommitted changes in {origin_workspace} conflict with {branch}. "
    if _pop_at(origin_workspace, head):
        return (f"{conflict}Restored your working tree and kept branch {branch}; merge it once those edits are committed "
                f"or stashed.")
    return (f"{conflict}Rolled back the merge and kept branch {branch}, but could not auto-pop stash@{{0}}; your "
            f"uncommitted edits are preserved in `git stash list`.")


def _merge_into_checkout(origin_workspace: str, origin_branch: str, head: str, branch: str, target: str,
                         stopped: Callable[[], bool] | None) -> str | None:
    """
    Merge `target` (`branch`, or its change as other commits) into the person's checkout, with their uncommitted work in
    the stash meanwhile. Why it couldn't, with the checkout as it was at `head`; None when it's merged.
    """
    new_files = files_added(origin_workspace, head, target) if stopped is not None else []
    stashed, error = _stash(origin_workspace, branch)
    if error is not None:
        return f"Could not stash uncommitted changes in {origin_workspace}: {error}. Kept branch {branch}."
    try:
        _end_if_stopped(stopped)
        merge = git_until_stopped(origin_workspace, "merge", "--no-edit", target, stopped=stopped)
        if merge.returncode == 0:
            _end_if_stopped(stopped)
    except Stopped:
        with clocks_paused():
            lost = _put_back(origin_workspace, head, new_files, stashed)
        raise (Stopped(lost) if lost else Stopped()) from None
    if merge.returncode != 0:
        said = (merge.stderr or merge.stdout).strip()
        git(origin_workspace, "merge", "--abort")
        if git(origin_workspace, "rev-parse", "--verify", "-q", "MERGE_HEAD").returncode == 0:
            # Git doesn't abort over files a hook changed during the merge, which would leave the checkout in the middle of it
            git(origin_workspace, "reset", "-q", "--hard", head)
        if stashed and not _pop(origin_workspace) and not _pop_at(origin_workspace, head):
            return (f"Uncommitted changes in {origin_workspace} couldn't be put back after merging {branch} failed ({said}): "
                    f"they're in `git stash list`, as stash@{{0}}. Kept branch {branch}.")
        return (f"Merge conflict merging {branch} into {origin_branch}: {said}. Aborted merge and kept branch {branch}.")
    return _unstash(origin_workspace, head, branch) if stashed else None


def merge_flow_branch(origin_workspace: str, origin_branch: str, branch: str, worktree: str | None = None,
                      delete_branch: bool = True, verify: Callable[[str, list[str]], str | None] | None = None,
                      base: str | None = None, stopped: Callable[[], bool] | None = None,
                      on_landed: Callable[[str], None] | None = None,
                      verify_rest: Callable[[str, list[str]], str | None] | None = None) -> tuple[bool, str]:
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

    With `base` (the branch started from a snapshot of the person's uncommitted files, see open_flow_worktree), only
    the work after it lands. Replayed onto the origin branch without the snapshot, and passing `verify` there, it
    is merged like any change; when it needs those files, it's applied to the person's working tree, uncommitted,
    for them to commit with their own work. A change that fails `verify` there needs them only if it passes with them:
    when the origin branch moved, `verify` runs on all three together to tell. When the change conflicts with commits
    made to the origin branch since, that is reported as a merge conflict and the working tree is left alone, whether or
    not it needs those files too.

    A branch the origin branch was merged into lands as one commit holding its net change, see flatten_merges; any
    other keeps its own commits. Where the repository's merge settings left part of the change out, that is said, and the
    branch is kept under another name.

    When `stopped()` turns true (the request was stopped, or the merge ran out of time) before the change has landed,
    it raises Stopped with nothing merged: `branch` is kept, and the checkout is put back as it was, even when the
    merge had begun there. The exception's message then says what couldn't be put back, if anything. A `verify` that
    raises Stopped ends it the same way.

    A `verify` or `verify_rest` that raises CheckUnfinished refuses the merge, with `branch` kept and nothing touched: it
    doesn't count as failing, so the change isn't taken to need the person's uncommitted files either.

    `on_landed` is given the commit at the origin branch's tip once the change is merged there; it isn't called for a
    change applied to the working tree uncommitted.
    """
    with git_merge_lock(origin_workspace, stopped):
        _end_if_stopped(stopped)
        cur = git(origin_workspace, "rev-parse", "--abbrev-ref", "HEAD")
        current_branch = cur.stdout.strip() if cur.returncode == 0 else ""
        if origin_branch and origin_branch != "HEAD" and current_branch != origin_branch:
            return (False, f"Origin checkout ({origin_workspace}) is on '{current_branch}', not '{origin_branch}'. "
                           f"Kept branch {branch}.")

        head = git(origin_workspace, "rev-parse", "HEAD")
        pre_merge_head = head.stdout.strip() if head.returncode == 0 else ""

        if not base and pre_merge_head:
            # A flow started from a snapshot of the person's uncommitted files carries it as a commit. Callers that
            # don't pass `base` (a home project's code from an older Modulus) would merge that snapshot into their
            # branch, committing their uncommitted and untracked files: find it here instead
            base = _snapshot_on(origin_workspace, pre_merge_head, branch)
        if pre_merge_head and already_on(origin_workspace, pre_merge_head, branch, base):
            if delete_branch:
                _delete_branch(origin_workspace, branch, worktree)
            if on_landed is not None:
                on_landed(pre_merge_head)
            return (True, f"Everything on {branch} is already on {origin_branch}: there was nothing left to merge.")
        target, began = branch, base
        if pre_merge_head:
            base, target, problem = flatten_merges(origin_workspace, origin_branch, pre_merge_head, branch, base)
            if problem:
                return (False, problem)
        try:
            if base and pre_merge_head:
                tip, why, conflicts = replay_after(origin_workspace, pre_merge_head, target, base, verify)
                if conflicts:
                    return (False, f"Merge conflict merging {branch} into {origin_branch}: commits made to "
                                   f"{origin_branch} since conflict with the change in {', '.join(conflicts)}. "
                                   f"{origin_branch} was not touched. Kept branch {branch}: merge {origin_branch} into "
                                   f"it, settle the conflict, and report again.")
                if tip is None:
                    applied, said = _apply_with_persons_files(origin_workspace, origin_branch, pre_merge_head, branch,
                                                              base, target, why, verify, verify_rest, stopped)
                    dropped = _keep_left_out(origin_workspace, base, target, branch, began, "", worktree,
                                             delete_branch) if applied else ""
                    if applied and delete_branch and not dropped:
                        _delete_branch(origin_workspace, branch, worktree)
                    return applied, f"{said}\n\n{dropped}" if dropped else said
                target = tip
            elif (verify is not None or verify_rest is not None) and pre_merge_head:
                problem = _check_merged_result(origin_workspace, pre_merge_head, branch, verify, verify_rest)
                moved = git(origin_workspace, "merge-base", "--is-ancestor", pre_merge_head, branch).returncode != 0
                if problem and not moved:
                    return (False, f"{branch} merged into {origin_branch} fails: {problem}\n{origin_branch} was not "
                                   f"touched. Kept branch {branch}: fix the problem, and report again.")
                if problem:
                    return (False, f"{origin_branch} moved since {branch} was checked, and the merged result fails: "
                                   f"{problem}\n{origin_branch} was not touched. Kept branch {branch}: merge "
                                   f"{origin_branch} into it, fix the problem, and report again.")
        except CheckUnfinished as exc:
            return (False, f"The check of {branch} merged into {origin_branch} came to no result, which says nothing "
                           f"against the change: {exc}\n{origin_branch} was not touched. Kept branch {branch}: report "
                           f"again to have it checked and merged once more.")

        _end_if_stopped(stopped)
        refused = _merge_into_checkout(origin_workspace, origin_branch, pre_merge_head, branch, target, stopped)
        if refused is not None:
            return False, refused

        run = FLOW_RUN.get()
        landed = git(origin_workspace, "rev-parse", "HEAD")
        if on_landed is not None and landed.returncode == 0:
            on_landed(landed.stdout.strip())
        if run is not None and landed.returncode == 0:
            # What the run's check was about: /pr shows it only for a branch that has this commit
            run.set(merged_commit=landed.stdout.strip())

        dropped = _keep_left_out(origin_workspace, pre_merge_head, "HEAD", branch, began, origin_branch, worktree,
                                 delete_branch) if pre_merge_head else ""
        if dropped:
            return (True, f"Merged {branch} into {origin_branch}.\n\n{dropped}")
        if delete_branch:
            # A replayed change has other commits than the branch's: git can't see the branch is merged
            _delete_branch(origin_workspace, branch, worktree, "-D" if target != branch else "-d")
            return (True, f"Merged {branch} into {origin_branch} and deleted {branch}.")
        return (True, f"Merged {branch} into {origin_branch}.")
