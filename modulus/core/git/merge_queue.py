# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Merges that go on after the request that made the change: each waits on a thread of its session's process until the
merges queued before it have ended, also those of other sessions on this machine that merge into the same repository.

The locks a merge takes on its way (worktree._git_merge_lock, machine_lock) go to whoever asks at the right moment. So
the order is kept here, in one list per repository in the home project's state folder
(~/.modulus/.modulus/merges/<repository>.json). A merge joins at the end of the list, and its turn comes when it's the
first; every change is a compare-and-swap of the whole list, so two that join at once have an order too.

An entry counts for as long as its process holds the entry's lock file (files.hold_file). When a session dies, the
next one to look takes its entries out of the list, and what became of the work is told by the report the merge left
for that case (reports.post_if_gone).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from modulus.core.git.branches import commit_tree, git, is_ancestor, merge_trees, work_start
from modulus.core.state.files import hold_file, is_held
from modulus.core.state.machine_lock import machine_store
from modulus.core.state.store import Conflict

# Seconds between two looks at whether it's a merge's turn
POLL = 0.5
# How long a session that closes waits for its merges to stop: they end their tests, and put the checkout back
CLOSING_SECONDS = 20.0
# How many of the merges ahead a new one is compared with: the nearest
MAX_COMPARED = 5

# What became of a merge: its facts as the `merge` event has them (`merged`, `commit`, `why_not_merged`, ...), and more
# to say about it
Outcome = tuple[dict[str, Any], str]


def _folder() -> Path:
    from modulus.core.project import home

    return home() / ".modulus" / "merges"


def _key(repo: str) -> str:
    """The list of the repository `repo` is a checkout or a worktree of."""
    found = subprocess.run(["git", "-C", repo, "rev-parse", "--git-common-dir"], capture_output=True, text=True)
    common = os.path.realpath(os.path.join(repo, found.stdout.strip() or ".git"))
    return f"merges/{hashlib.sha256(common.encode()).hexdigest()[:16]}.json"


def _entries(data: bytes | None) -> list[dict[str, Any]]:
    try:
        found = json.loads(data or b"[]")
    except ValueError:
        found = []
    return [e for e in found if isinstance(e, dict) and e.get("id")] if isinstance(found, list) else []


def _live(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in entries if is_held(str(e.get("lock") or ""))]


def _change(key: str, change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Change a repository's list, without the entries of dead sessions, and return what it is now."""
    store = machine_store()
    while True:
        entry = store.get(key)
        before = _entries(entry.data if entry is not None else None)
        after = change(_live(before))
        if after == before:
            return after
        try:
            if after:
                store.put(key, json.dumps(after).encode(), if_generation=entry.generation if entry is not None else None)
            elif entry is not None:
                store.delete(key, if_generation=entry.generation)
            return after
        except Conflict:
            continue


def queued(repo: str | None = None) -> list[dict[str, Any]]:
    """The merges queued or going on this machine, in order: into `repo`, or into any repository."""
    store = machine_store()
    keys = [_key(repo)] if repo is not None else [k for k in store.list("merges/") if k.endswith(".json")]
    return [e for key in keys if (entry := store.get(key)) is not None for e in _live(_entries(entry.data))]


# This process's merges, by id
_going: dict[str, QueuedMerge] = {}
_lock = threading.Lock()


class QueuedMerge:
    """
    A merge that waits its turn and then runs `land(stopped)`, which returns what became of it. `tell(outcome)` is
    called once, however it ends. `into` is the branch it merges into, and `base` the snapshot of the person's
    uncommitted files that `branch` started from, which doesn't merge: conflicts_ahead needs them.
    """

    def __init__(self, repo: str, branch: str, worktree: str, land: Callable[[Callable[[], bool]], Outcome],
                 tell: Callable[[Outcome], None], into: str = "", base: str | None = None):
        self.id = uuid.uuid4().hex
        self.branch, self.worktree = branch, worktree
        self._land, self._tell = land, tell
        self._stop, self._ready = threading.Event(), threading.Event()
        self._settled = False
        self._settling = threading.Lock()
        self._key = _key(repo)
        self.lock = _folder() / f"{self.id}.lock"
        self.lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._held = hold_file(self.lock)
        self._entry = {"id": self.id, "branch": branch, "worktree": worktree, "lock": str(self.lock),
                       "pid": os.getpid(), "pane": os.environ.get("REX_BLOCK", ""), "since": time.time(),
                       "into": into, "base": base}
        try:
            # How many are ahead of it
            self.ahead = self._place()
        except BaseException:
            self._let_go()
            raise
        with _lock:
            _going[self.id] = self
        self._thread = threading.Thread(target=self._run, name=f"merge-{branch}", daemon=True)

    def _place(self) -> int:
        """Its place in the list, 0 when it's its turn. It joins at the end when it isn't there."""
        entries = _change(self._key, lambda es: es if any(e["id"] == self.id for e in es) else [*es, self._entry])
        return next(i for i, e in enumerate(entries) if e["id"] == self.id)

    def conflicts_ahead(self, repo: str) -> dict[str, list[str]]:
        """
        The branches ahead of it that it conflicts with once they land, nearest last, and the files. Only what can be
        told without a checkout: a branch that's gone, or that conflicts with the origin branch itself, is left out.
        """
        entries, into = queued(repo), self._entry["into"]
        place = next((i for i, e in enumerate(entries) if e["id"] == self.id), 0)
        near = [e for e in entries[:place] if into and e.get("into") == into][-MAX_COMPARED:]
        head = git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{into}^{{commit}}").stdout.strip()
        if not near or not head:
            return {}
        start = work_start(repo, head, self._entry["base"], self.branch)
        now = merge_trees(repo, head, self.branch, base=start)
        if now is None:
            return {}
        found = {}
        for other in near:
            branch = other["branch"]
            landed = merge_trees(repo, head, branch, base=work_start(repo, head, other.get("base"), branch))
            if landed is None or landed.conflicts or is_ancestor(repo, branch, self.branch):
                continue
            after = merge_trees(repo, commit_tree(repo, landed.tree, [head], f"modulus: {branch} landed"), self.branch, base=start)
            if after is not None and (files := [f for f in after.conflicts if f not in now.conflicts]):
                found[branch] = files
        return found

    def _let_go(self) -> None:
        self.lock.unlink(missing_ok=True)
        self._held.close()

    def start(self, ready: threading.Event) -> None:
        """Begin once `ready` is set: the request that made the change has let go of its worktree."""
        self._ready = ready
        self._thread.start()

    def _wait_for_turn(self) -> None:
        from modulus.core.resources.agent import Stopped

        while not self._ready.wait(POLL):
            if self._stop.is_set():
                raise Stopped()
        while not self._stop.is_set():
            try:
                if self._place() == 0:
                    return
            except OSError as exc:      # a full or slow disk: its place is kept
                print(f"[modulus] warning: the merge queue couldn't be read, and is tried again: {exc}", file=sys.stderr)
            self._stop.wait(POLL)
        raise Stopped()

    def _run(self) -> None:
        from modulus.core.resources.agent import Stopped

        try:
            self._wait_for_turn()
            outcome = self._land(self._stop.is_set)
        except Stopped as exc:
            lost = str(exc) if str(exc) != str(Stopped()) else ""
            outcome = self._not_merged("the worker's session closed before its merge ended", lost)
        except Exception as exc:
            outcome = self._not_merged(f"the merge broke: {type(exc).__name__}: {exc}")
        self._settle(outcome)

    def _not_merged(self, why: str, more: str = "") -> Outcome:
        return {"merged": False, "why_not_merged": why, "branch": self.branch, "worktree": self.worktree}, more

    def withdraw(self) -> None:
        """Leave the queue without a word: it was never started, and its request merges the change itself."""
        self._settle(None)

    def _settle(self, outcome: Outcome | None) -> None:
        """Tell what became of it, then let the next one go. Only the first time."""
        with self._settling:
            if self._settled:
                return
            self._settled = True
            try:
                if outcome is not None:
                    self._tell(outcome)
            except Exception as exc:
                print(f"[modulus] warning: how the merge of {self.branch} ended couldn't be told: {exc}", file=sys.stderr)
            finally:
                with _lock:
                    _going.pop(self.id, None)
                with contextlib.suppress(OSError):      # without its lock, it's taken out by the next one that looks
                    _change(self._key, lambda es: [e for e in es if e["id"] != self.id])
                self._let_go()

    def _close(self, deadline: float) -> None:
        if self._thread.ident is not None:
            self._thread.join(max(0.0, deadline - time.monotonic()))
        self._settle(self._not_merged("the worker's session closed while it was merging, and it didn't stop in time: "
                                      "check whether it landed"))


def going() -> list[QueuedMerge]:
    """This process's merges that haven't ended, in the order they were queued."""
    with _lock:
        return list(_going.values())


def going_line(merges: list[QueuedMerge]) -> str:
    """Which merges are still going, in a few words ("1 merge is still going (modulus/coding-1)"); "" for none."""
    if not merges:
        return ""
    count = "1 merge is" if len(merges) == 1 else f"{len(merges)} merges are"
    return f"{count} still going ({', '.join(m.branch for m in merges)})"


def close() -> None:
    """The session closes: stop its merges, and have each tell that it didn't land and where the work is."""
    merges = going()
    for merge in merges:
        merge._stop.set()
    deadline = time.monotonic() + CLOSING_SECONDS
    for merge in merges:
        merge._close(deadline)
