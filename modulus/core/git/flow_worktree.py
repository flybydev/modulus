# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Running a flow in a git worktree and on a branch of its own: making them, working there, and what stays of them after."""

import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import IO, Any

from modulus.core.git.run import git
from modulus.core.git.tidying import tidy_in_background
from modulus.core.git.worktree import (
    LEFTOVER_MESSAGE,
    has_work,
    hold_worktree,
    making_worktree,
    snapshot_working_tree,
    uncommitted_files,
)
from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE

# The record of the run whose flow worktree this is, for merge_flow_branch to note the commit it landed: not in a flow
# inside another isolated one, whose merge isn't where the run's change landed
FLOW_RUN: ContextVar[Any] = ContextVar("modulus_flow_run", default=None)


class FlowWorktree:
    """The worktree a flow runs in, which one of its steps can take over for work that goes on after the request."""

    def __init__(self, place: "_Place", run: Any):
        self.path, self.inside = place.path, place.inside
        self.place, self._run = place, run
        self.handed_over = False
        self.released = threading.Event()   # set once the flow is done with a worktree that was handed over

    def hand_over(self) -> None:
        """From here on the flow leaves the folder and its branch alone when it ends: whoever took it removes it."""
        self.handed_over = True

    @contextmanager
    def entered(self):
        """Work in it as the flow did, on a thread that has none of the flow's context."""
        place = self.place
        values: list[tuple[ContextVar[Any], Any]] = [
            (WORKSPACE_OVERRIDE, self.path), (ORIGIN_WORKSPACE, place.repo_root), (ORIGIN_BRANCH, place.origin_branch),
            (ORIGIN_BASE, place.base), (FLOW_RUN, self._run), (_READ_ONLY_CHECKOUT, False)]
        tokens = [(var, var.set(value)) for var, value in values]
        try:
            yield
        finally:
            for var, token in reversed(tokens):
                var.reset(token)


_FLOW_WORKTREE: ContextVar[FlowWorktree | None] = ContextVar("modulus_flow_worktree", default=None)


def current_flow_worktree() -> FlowWorktree | None:
    """
    The worktree of the isolated flow running here, for work that goes on after the request. None outside one, and in
    one whose work lands in another flow's worktree: that may be gone by then.
    """
    here = _FLOW_WORKTREE.get()
    return None if here is None or here.inside else here


# Set while an isolated flow runs nodes that don't need its worktree (isolation = "none") in the person's checkout
_READ_ONLY_CHECKOUT: ContextVar[bool] = ContextVar("modulus_read_only_checkout", default=False)


def in_read_only_checkout() -> bool:
    """Whether tools work in the person's own checkout for a flow that isolates its changes, so must not change it."""
    return _READ_ONLY_CHECKOUT.get()


@contextmanager
def read_only_checkout(checkpoint=None):
    """
    Run the nodes of an isolated flow that don't need its worktree in the person's checkout, read-only. They work
    from the repository's root, as they would in the worktree, wherever in it Modulus was started.
    """
    if checkpoint is not None:
        # A run that ends without a worktree spent nothing on one; making one replaces this
        checkpoint.record.data.setdefault("worktree_seconds", {"total": 0.0, "snapshot": 0.0})
    tok_ws = WORKSPACE_OVERRIDE.set(_repo_root() or WORKSPACE_OVERRIDE.get())
    tok_read = _READ_ONLY_CHECKOUT.set(True)
    try:
        yield
    finally:
        _READ_ONLY_CHECKOUT.reset(tok_read)
        WORKSPACE_OVERRIDE.reset(tok_ws)


def _repo_root() -> str:
    """The root of the checkout or worktree that work happens in here; "" outside a repository."""
    folder = WORKSPACE_OVERRIDE.get() or os.environ.get("MODULUS_CWD") or os.getcwd()
    return git(folder, "rev-parse", "--show-toplevel").stdout.strip()


def _nested() -> bool:
    """Whether another isolated flow runs the flow that starts or ends here."""
    return _FLOW_WORKTREE.get() is not None or in_read_only_checkout()


def _around(root: str) -> "_Place | None":
    """The flow around the one that starts here, when `root` is its worktree, which work from here lands in then."""
    outer = _FLOW_WORKTREE.get()
    return outer.place if outer is not None and os.path.realpath(outer.path) == os.path.realpath(root) else None


def _branch_around(root: str) -> str | None:
    """That flow's branch, made again when its own merge step landed and deleted it: a commit on no branch would be lost."""
    if (outer := _around(root)) is None:
        return None
    if git(root, "checkout", "-q", "-b", outer.branch).returncode == 0:         # it fails when there is one
        outer.base = git(root, "rev-parse", "HEAD").stdout.strip() or None      # what's there so far has landed
    return outer.branch


def included(files: list[str]) -> str:
    """What a worktree made from a snapshot of the person's checkout holds, and where a change on them lands."""
    count = f"{len(files)} uncommitted file{'' if len(files) == 1 else 's'}"
    names = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
    return (f"the worktree includes your {count} as they are ({names}). A change that needs them is applied to "
            f"your working tree, uncommitted; one that doesn't is committed without them")


def _commit_leftovers(wt_dir: str, branch: str, message: str) -> str | None:
    """Commit every changed and new file in a flow's worktree to its branch: git's error if that failed, or None."""
    # merge_flow_branch may have detached HEAD: reattach to `branch`, so the commit isn't orphaned
    head_ref = git(wt_dir, "symbolic-ref", "--short", "-q", "HEAD")
    if head_ref.returncode != 0 or head_ref.stdout.strip() != branch:
        git(wt_dir, "checkout", "-B", branch)
    git(wt_dir, "add", "-A")
    commit = git(wt_dir, "commit", "--no-verify", "-m", message)
    if commit.returncode != 0:
        commit = git(wt_dir, "-c", "user.name=Modulus", "-c", "user.email=modulus@local", "commit", "--no-verify", "-m",
                     message)
    return None if commit.returncode == 0 else commit.stderr.strip() or commit.stdout.strip() or "git commit failed"


@dataclass
class _Place:
    """The folder and the branch a flow works in, and where its work goes."""

    path: str
    branch: str
    repo_root: str
    origin_branch: str
    base: str | None = None             # the snapshot of the person's files it started from
    held: IO[bytes] | None = None       # see hold_worktree

    @property
    def inside(self) -> bool:
        """Whether its work lands in the worktree of the flow around it (asked where the flow starts, not in it)."""
        return _around(self.repo_root) is not None

    def recorded(self) -> dict[str, str]:
        """The branch as the run's record keeps it."""
        return {"branch": self.branch, "repo_root": self.repo_root, "origin_branch": self.origin_branch,
                **({"base": self.base} if self.base else {})}

    def release(self) -> None:
        if self.held is not None:
            self.held.close()


def _safe_name(flow_name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", flow_name).strip("-") or "flow"


def _saved_place(saved: dict, flow_name: str) -> _Place | None:
    """The worktree a run's record names, made again from its branch when the folder is gone; None without the branch."""
    root, branch, path = saved["repo_root"], saved["branch"], saved.get("path")
    origin_branch, base = saved.get("origin_branch") or "HEAD", saved.get("base")
    if path and os.path.isdir(path):
        held = hold_worktree(path)     # first: a flow that starts now may be removing it
        place = _Place(path, branch, root, origin_branch, base, held)
        current = git(path, "rev-parse", "--abbrev-ref", "HEAD")
        if current.returncode == 0 and current.stdout.strip() == branch:
            return place
        place.release()
    if not os.path.isdir(root):
        return None
    with making_worktree(root):
        if git(root, "rev-parse", "--verify", f"refs/heads/{branch}").returncode != 0:
            return None
        git(root, "worktree", "prune")
        path = tempfile.mkdtemp(prefix=f"modulus-flow-{_safe_name(flow_name)}-")
        if git(root, "worktree", "add", path, branch).returncode != 0:
            shutil.rmtree(path, ignore_errors=True)
            return None
    return _Place(path, branch, root, origin_branch, base)


def _new_place(flow_name: str, took: dict[str, float], store: Any) -> tuple[_Place | None, list[str]]:
    """
    A new worktree and branch from the person's checkout as it is, and their uncommitted files that are in it. No place
    outside a repository, or when git can't make one. `took` gets how long the snapshot took.
    """
    root = _repo_root()
    if not root:
        return None, []
    current = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    name = _safe_name(flow_name)
    place = _Place(tempfile.mkdtemp(prefix=f"modulus-flow-{name}-"), f"modulus/{name}-{secrets.token_hex(4)}", root,
                   _branch_around(root) or (current.stdout.strip() if current.returncode == 0 else "HEAD"))
    snapshotting = time.monotonic()
    files = uncommitted_files(root)
    if files:
        try:
            place.base = snapshot_working_tree(root)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            files = []
            print(f"[modulus] warning: couldn't include the uncommitted files in the worktree: {exc}", file=sys.stderr)
    took["snapshot"] = time.monotonic() - snapshotting
    with making_worktree(root):
        added = git(root, "worktree", "add", "-b", place.branch, place.path, place.base or "HEAD")
    if added.returncode != 0:
        shutil.rmtree(place.path, ignore_errors=True)
        if not place.inside:
            tidy_in_background(root, place.origin_branch, store)
        return None, []
    return place, files


def _commit_earlier_work(place: _Place) -> None:
    """
    Commit what a killed request left uncommitted. As commits its files are seen to be ahead of the origin branch, so
    they're checked as part of this change instead of passing for what was there before it.
    """
    dirty = git(place.path, "status", "--porcelain")
    error = dirty.stderr.strip() or "git status failed" if dirty.returncode != 0 else None
    if dirty.stdout.strip():
        error = _commit_leftovers(place.path, place.branch, "modulus: uncommitted work of an earlier request")
    if error:
        place.release()
        raise RuntimeError(f"couldn't commit the work an earlier request left in {place.path} (branch {place.branch}), "
                           f"so it can't be checked: {error}. Fix that and send the message again, or start afresh "
                           f"with /new")


def _remove_or_keep(place: _Place, preserved: bool) -> dict[str, str] | None:
    """
    Remove the worktree of a flow that is done, and its branch when that has nothing the origin branch doesn't. A branch
    that's kept is returned as the run's record keeps it. `preserved` says that the person was told of it already.
    """
    root, branch = place.repo_root, place.branch
    git(root, "worktree", "remove", "--force", place.path)
    shutil.rmtree(place.path, ignore_errors=True)
    if git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        return None
    # From a snapshot, only the work after it counts: the snapshot is the person's, and theirs to commit
    ahead = git(root, "rev-list", "--count", f"{place.base or place.origin_branch or 'HEAD'}..{branch}")
    if ahead.returncode != 0:
        return None
    if ahead.stdout.strip() == "0":
        git(root, "branch", "-D", branch)
        return None
    if _nested() or not preserved:
        missing = ": the next steps of the flow around it don't have that work" if _nested() else ""
        print(f"[modulus] warning: kept branch {branch} with unmerged commits{missing}", file=sys.stderr)
    return place.recorded()


def saved_worktree(checkpoint: Any) -> dict | None:
    """
    The worktree the run's record names for the flow with this checkpoint: "worktree" is the outermost isolated flow's,
    "worktrees" has the others' by key. One that names no flow (an older record's, or the last request's) is the
    outermost's, unless that had finished.
    """
    data, key, done = checkpoint.record.data, checkpoint.key, (checkpoint.load() or {}).get("done")
    with checkpoint.record._lock:
        first = data.get("worktree")
        if isinstance(first, dict) and not first.get("flow") and not done and not _nested():
            first["flow"] = key
        return first if isinstance(first, dict) and first.get("flow") == key else data.get("worktrees", {}).get(key)


def _save_worktree(checkpoint: Any, worktree: dict[str, str] | None, kept: dict[str, str] | None = None) -> None:
    """Note this flow's worktree on the run's record, or take it off, and note the branch that's `kept` instead."""
    data, key = checkpoint.record.data, checkpoint.key
    with checkpoint.record._lock:
        first = data.get("worktree")
        free = not isinstance(first, dict) and not _nested() and key not in data.get("worktrees", {})
        mine = free or isinstance(first, dict) and first.get("flow") == key
        place, name = (data, "worktree") if mine else (data.setdefault("worktrees", {}), key)
        place.pop(name, None)
        if worktree:
            place[name] = {**worktree, "flow": key}
        if kept and not _nested():
            # Not under "worktree": another isolated flow of this run must not start on it
            data["kept_branch"] = kept
    checkpoint.record.save()


@contextmanager
def open_flow_worktree(flow_name: str, checkpoint=None, on_event: Callable[[dict], None] | None = None):
    """
    Run a flow in its own git worktree and branch so concurrent flow runs (or multiple terminal instances) don't collide
    on the working tree. Subagents with isolation = "worktree" inherit WORKSPACE_OVERRIDE and branch from its branch.

    On exit, any uncommitted changes in the worktree are committed to the run branch so work is never lost (even on a
    normal give-up exit). When a run exits via exception (stopped, paused, or failed), the worktree and branch are kept
    so a subsequent resume reuses them. When a run finishes normally, the worktree directory is removed and the branch
    is deleted only if it has no unmerged commits relative to the origin branch; a kept branch stays on the run's
    record, so the session's next request carries on from it (see RunStore.carry_worktree).

    A flow inside another isolated one starts from that one's worktree as it is then, or from the repository its node's
    `workspace` names. The branch there is its origin branch, and only a merge step of its own brings its work to it.

    A worktree that a step handed over (FlowWorktree.hand_over) is left as it is, however the run ends, and isn't on
    its record any more: the session's next request starts in a new one.

    When the person's checkout has uncommitted or untracked files, a new worktree starts from a snapshot of it (a commit
    on top of HEAD, made without touching their index), so the agents see what the person sees. The snapshot is the
    run's `base`: merge_flow_branch lands only the work after it. `on_event` is told of it, and of a start on a kept
    branch, as "warning" events.

    The run's record keeps how long its first worktree took to be ready (`worktree_seconds`: the total, and in it the
    snapshot), for `modulus insights`. Tidying up after earlier flows isn't in it: that goes on in the background.
    """
    started = time.monotonic()
    took = {"snapshot": 0.0}
    record = checkpoint.record if checkpoint is not None else None
    store = record.store if record is not None else None
    saved = saved_worktree(checkpoint) if checkpoint is not None else None
    if not isinstance(saved, dict) or (saved.get("carried") and not has_work(saved)):
        saved = {}
    elif branch := _branch_around(root := _repo_root()):    # which may be another folder now, or be there only now
        saved = {**saved, "repo_root": root, "origin_branch": branch}
    place = _saved_place(saved, flow_name) if saved.get("repo_root") and saved.get("branch") else None
    carried = place is not None and bool(saved.get("carried"))
    made_new, snapshot_of = place is None, []
    if place is None:
        place, snapshot_of = _new_place(flow_name, took, store)
        if place is None:
            yield       # in the person's own checkout, or wherever it was started
            return

    if record is not None:
        if carried and saved.get("path"):
            record.own_worktree(saved["path"])
        # The first only: a resumed run's worktree isn't part of how long the request took to start
        if not (record.data.get("worktree_seconds") or {}).get("total"):
            took["total"] = time.monotonic() - started
            record.data["worktree_seconds"] = {k: round(v, 3) for k, v in took.items()}
        _save_worktree(checkpoint, {"path": place.path, **place.recorded()})
    place.held = place.held or hold_worktree(place.path)
    if made_new and not place.inside:       # what landed on another flow's branch may not be anywhere else yet
        tidy_in_background(place.repo_root, place.origin_branch, store)
    if carried:
        _commit_earlier_work(place)
    if on_event is not None:
        if carried:
            on_event({"event": "warning", "flow": flow_name,
                      "text": f"carrying on from branch {place.branch}, where this conversation's last request left "
                              f"unmerged work (/new starts from {place.origin_branch})"})
        if snapshot_of and not place.inside:
            on_event({"event": "warning", "flow": flow_name, "text": included(snapshot_of)})

    here = FlowWorktree(place, None if _nested() else record)
    completed = False
    try:
        with here.entered():
            token = _FLOW_WORKTREE.set(here)
            try:
                yield
            finally:
                _FLOW_WORKTREE.reset(token)
        completed = True
    finally:
        if here.handed_over:
            here.released.set()
            if record is not None:
                _save_worktree(checkpoint, None)
        else:
            preserved = False
            status = git(place.path, "status", "--porcelain")
            if status.returncode == 0 and status.stdout.strip():
                run_id = record.id if record is not None else "unknown"
                if _commit_leftovers(place.path, place.branch, f"{LEFTOVER_MESSAGE} {run_id}") is None:
                    preserved = True
                    print(f"[modulus] warning: preserved uncommitted work on branch {place.branch}", file=sys.stderr)
            if completed:
                kept = _remove_or_keep(place, preserved)
                if record is not None:
                    _save_worktree(checkpoint, None, kept)
        place.release()
