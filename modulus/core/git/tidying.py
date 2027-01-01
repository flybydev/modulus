# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Clearing what earlier flows left behind, once their work is proved to be on the origin branch or nothing uses them."""

import json
import os
import re
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from modulus.core.git.branches import already_on, is_ancestor, work_start
from modulus.core.git.run import git
from modulus.core.git.runs import Runs
from modulus.core.git.worktree import (
    _BRANCHES_LOCK,
    SNAPSHOT_MESSAGE,
    _hold_worktree,
    _in_use_file,
    _repo_lock,
    _snapshot_at_start,
    _worktrees,
)
from modulus.core.state.files import write_atomic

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
# In the repository's git folder: the tips whose work wasn't on the origin branch, and where that was then
_NOT_LANDED = "modulus-not-landed.json"
# In the repository's git folder: held by the one process that is tidying the repository
_TIDY_LOCK = "modulus-tidy.lock"


def _last_touched(path: str) -> float:
    """When anything in a worktree last changed: its folder, its own git files (HEAD, index), or a file in it."""
    newest = 0.0
    git_dir = git(path, "rev-parse", "--absolute-git-dir")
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
            if then == self.origin or time.monotonic() > self._until:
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
        with suppress(OSError):
            write_atomic(self._file, json.dumps(self._asked))


def _detached_from(path: str) -> str | None:
    """The flow branch a worktree with a detached HEAD was on before, from its reflog; None if it wasn't on one."""
    for line in git(path, "log", "-g", "--format=%gs", "HEAD", "--").stdout.splitlines():
        left = re.match(r"checkout: moving from (\S+) to ", line)
        if left:
            return left[1] if _FLOW_BRANCH.fullmatch(left[1]) else None
    return None


def _remove_left_worktrees(repo_root: str, landed: _Landed, runs: Runs, queued: set[str]) -> None:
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
    from modulus.core.git import merge_queue
    from modulus.core.runs import RunRecord
    from modulus.core.state.machine_lock import machine_store

    git(repo_root, "worktree", "prune")
    queue = merge_queue.queued(repo_root)
    queued = {os.path.realpath(str(e.get("worktree"))) for e in queue} | {str(e.get("branch")) for e in queue}
    landed, runs = _Landed(repo_root, origin_branch), Runs([store, machine_store()], RunRecord)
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
        with _repo_lock(repo_root, _BRANCHES_LOCK) as alone:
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
    def work() -> None:
        try:
            with _repo_lock(repo_root, _TIDY_LOCK, wait=False) as mine:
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
