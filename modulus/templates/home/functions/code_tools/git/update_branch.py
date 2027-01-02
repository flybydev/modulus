# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""update_branch: bring a flow worktree's branch up to its origin branch, which moved while the agent worked.

The origin branch goes in as a merge commit (or a fast-forward, for a branch with no commits), the form
merge_flow_branch lands as one commit. All the merge does to the agent's uncommitted work, conflicts included, stays
uncommitted on top of it, so no commit ever holds conflict markers and a stopped run resumes like any other.

What the rest of the flow compares with moves along: the baseline, and the file contents /undo puts back (rewind.py).
Otherwise the origin branch's changes would pass for the request's, and /undo would take them back.

While conflicts wait to be settled, a ref (refs/modulus/update/<branch>) holds the branch and files as they were. It is
in the repository, not in the worktree, so it outlives both the process and the worktree. rewind.py keeps /undo's
contents from before the update beside its own, for as long. A later request can put the update back too: its baseline,
taken with the origin branch's commits in the branch, is then worked out again.
"""

import json
import os
import shlex
from pathlib import Path
from typing import Annotated, Any

from code_tools.git import rewind
from code_tools.state import baselines, plans, tree_state, workspace
from modulus.core.git.branches import commit_tree, is_ancestor, left_out, merge_trees, with_versions_of, work_start
from modulus.core.git.run import git
from modulus.core.resources.tool import function

WAITING = "refs/modulus/update/"
# What the agent had settled of an update it then put back
SET_ASIDE = "refs/modulus/set-aside/"
# What a git operation the agent started by hand leaves in the git folder until it's finished
UNDER_WAY = {"MERGE_HEAD": "merge", "CHERRY_PICK_HEAD": "cherry-pick", "REVERT_HEAD": "revert",
             "rebase-merge": "rebase", "rebase-apply": "rebase"}
# Baseline results that are about the files as they were before the update. A full run is one too, at the check
# (full_tree) or at a merge that was refused (merge_run, merge_flaky), and so is one the check left to the merge
# (full_run_due): the next check decides again what the updated files need. The static checks' findings (check_findings)
# are worked out on the new snapshot when a check needs them
RESULTS = ("check_findings", "command", "failing", "ok", "summary", "test_count", "failed_before", "undecided",
           "checked_state", "evidence", "evidence_state", "full_run_due", "full_tree", "merge_run", "merge_flaky",
           "tests_run", "merge_tests", "first_look", "check_unfinished")

# Its files may have changed, but not yet what the rest of the flow compares them with
CUT_OFF = ("An update of this branch was cut off before it was done. Call update_branch with action=\"put_back\" to have "
           "everything as it was, then update again.")

# For put_back in the same request: the baseline from before an update, by workspace
_before_update: dict[Path, dict] = {}


def _out(*args: str) -> str:
    """A git command's output in the worktree; raises with git's error."""
    done = git(workspace(), *args)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout.strip()


def _names(*args: str) -> list[str]:
    """The files a git command (with -z) lists; raises with git's error, since none listed would read as none there."""
    done = git(workspace(), *args)
    # git grep ends with 1 when nothing matches
    if done.returncode != 0 and not (args[0] == "grep" and done.returncode == 1):
        raise RuntimeError(done.stderr.strip() or f"git {args[0]} failed")
    return [name for name in done.stdout.split("\0") if name]


def _branch() -> str:
    return git(workspace(), "branch", "--show-current").stdout.strip()


def _ref() -> str:
    return WAITING + (_branch() or f"detached/{workspace().name}")


def _waiting() -> dict[str, Any] | None:
    """The update whose conflicts aren't settled yet, if there is one."""
    found = git(workspace(), "log", "-1", "--format=%B", _ref(), "--")
    return json.loads(found.stdout) if found.returncode == 0 and found.stdout.strip() else None


def _remember(waiting: dict[str, Any]) -> None:
    """Keep an update as waiting, with the files and commits it needs to be put back (its parents)."""
    work = waiting["work"]
    _out("update-ref", _ref(), commit_tree(workspace(), f"{work}^{{tree}}", [work, waiting["origin"]],
                                           json.dumps(waiting)))


def _with_markers(waiting: dict[str, Any]) -> list[str]:
    """The files that still have this update's conflict markers: they name its two commits, so others don't count."""
    pattern = f"^[<>|]{{7,}} ({waiting['work']}|{waiting['origin']})"
    return sorted(_names("grep", "--no-color", "--untracked", "-lIzE", "-e", pattern))


def _in_the_way(old: str, new: str) -> list[str]:
    """
    Files on disk that aren't in tree `old`, where tree `new` adds a file, a folder, or a file in place of a folder:
    ones git ignores, which `git read-tree -u` overwrites without a word.
    """
    root = workspace()
    known = set(_names("ls-tree", "-r", "-z", "--name-only", "--full-tree", old))
    found: set[str] = set()
    for name in _names("diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", old, new):
        for path in (Path(name), *Path(name).parents[:-1]):
            full = root / path
            if full.is_dir() and not full.is_symlink():
                inside = [f for f in full.rglob("*") if f.is_symlink() or not f.is_dir()] if path == Path(name) else []
                found.update(rel for f in inside if (rel := f.relative_to(root).as_posix()) not in known)
            elif os.path.lexists(full) and path.as_posix() not in known:
                found.add(path.as_posix())
    return sorted(found)


def _switch(old: str, new: str, move: tuple[str, str], why: str) -> None:
    """
    Turn the worktree's files from tree `old`, which they are now, into tree `new`, and its branch from commit
    `move[0]` to `move[1]`. Files that differ from the branch are left uncommitted, new ones untracked. Raises
    RuntimeError, with nothing changed unless git failed after the files were written.
    """
    root = workspace()
    in_the_way = _in_the_way(old, new)
    if in_the_way:
        raise RuntimeError(f"files git ignores here are in the way: {', '.join(in_the_way[:10])}. Move them first")
    index = root / _out("rev-parse", "--git-path", "index")
    saved = index.read_bytes()
    try:
        _out("read-tree", old)
        git(root, "update-index", "-q", "--refresh")
        _out("read-tree", "-m", "-u", old, new)
    except RuntimeError:
        index.write_bytes(saved)
        raise
    try:
        _out("update-ref", "-m", why, "HEAD", move[1], move[0])
    except RuntimeError:
        _out("read-tree", "-m", "-u", new, old)
        index.write_bytes(saved)
        raise
    _out("reset", "-q")
    # A new file an ignore rule covers was added on purpose: untracked, git would no longer see it
    ignored = set(_names("ls-files", "-z", "--others", "--ignored", "--exclude-standard"))
    forced = [name for name in _names("diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", move[1], new)
              if name in ignored]
    if forced:
        _out("--literal-pathspecs", "add", "-f", "--", *forced)


def _move_baseline(origin: str, state: str) -> str:
    """
    Take the origin branch's commits into the baseline's snapshot, and drop the results that were about the old one:
    a test main broke isn't this change's fault, and one main fixed doesn't excuse it. Returns what to tell the agent.
    """
    root = workspace()
    before = baselines.get(root, {})
    snapshot = before.get("snapshot")
    if not snapshot:
        return ""
    if is_ancestor(root, snapshot, origin):
        moved = origin
    else:
        merged = merge_trees(root, snapshot, origin)
        if merged is None:
            return ""
        tree = with_versions_of(root, merged.tree, origin, merged.conflicts)
        moved = commit_tree(root, tree, [snapshot, origin], "modulus: baseline after an update")
    # A new dict: put_back gives back the old one
    now = {key: value for key, value in before.items() if key not in RESULTS}
    # Where the request began: the merge step tells from it whether work of this request has landed already
    now.update(snapshot=moved, state=f"commit:{moved}", began=before.get("began") or snapshot)
    if before.get("start") == state:
        now["start"] = tree_state()        # still nothing of this request's own: the merge step asks that
    baselines[root] = now
    return ("The baseline moved along: the check, the review and the diff compare with the new base, and test results "
            "from the old one are dropped (what fails now is run there again, to tell old failures from yours).")


def _count(number: int, what: str) -> str:
    return f"{number} {what}{'' if number == 1 else 's'}"


def _conflict_help(waiting: dict[str, Any], origin_branch: str) -> str:
    listed = "\n".join(f"- {note}" for note in waiting["notes"] or waiting["files"])
    return (f"{listed}\n\nIn the files, the side marked {waiting['work'][:10]} is yours and the one marked "
            f"{waiting['origin'][:10]} is {origin_branch}'s. A file deleted on one side, or a binary one, has no "
            f"markers: decide which version stays. Read them again, keep what both sides meant, then call "
            f"update_branch with action=\"finish\" (no git commands needed). To go back to how everything was before the "
            f"update, call it with action=\"put_back\".")


def unfinished() -> str | None:
    """Why the flow can't check or merge yet: an update whose conflicts aren't settled (None: there's none)."""
    waiting = _waiting()
    if waiting is None:
        return None
    if not waiting.get("ready"):
        return CUT_OFF
    try:
        marked = _with_markers(waiting)
        left = f"conflict markers are left in {', '.join(marked[:20])}" if marked else "its conflicts looked settled"
    except RuntimeError as e:
        left = f"git couldn't look for conflict markers: {e}"
    return (f"An update of this branch isn't finished ({left}). Settle them and call update_branch with "
            f"action=\"finish\", or action=\"put_back\" to undo the update.")


@function("Bring your flow branch up to its origin branch's current commit, when that moved while you worked and conflicts "
          "with your change or has something it needs. Works only on your own worktree, and keeps uncommitted work. "
          "Conflicts are left in the files and listed: settle them, then call it with action=\"finish\", or with "
          "action=\"put_back\" to have everything as it was before. Use it instead of git merge or git rebase.")
def update_branch(action: Annotated[str, "\"update\", or for an update with conflicts \"finish\" or \"put_back\""]
                  = "update") -> str:
    from modulus.core.resources.agent import ORIGIN_BASE, ORIGIN_BRANCH, ORIGIN_WORKSPACE

    origin_folder, origin_branch = ORIGIN_WORKSPACE.get(), ORIGIN_BRANCH.get()
    root = workspace()
    if action not in ("update", "finish", "put_back"):
        raise ValueError('action is "update", "finish" or "put_back"')
    if not origin_folder or not origin_branch or root == Path(origin_folder).resolve():
        raise ValueError("this isn't a flow worktree with a branch of its own, so there's nothing to update")
    if plans.get(root) == "pending":
        raise ValueError("files can't change until the person approves the plan")
    waiting = _waiting()
    try:
        if action != "update":
            if waiting is None:
                raise ValueError("no update is waiting to be finished or put back")
            return _finish(waiting, origin_branch) if action == "finish" else _put_back(
                waiting, origin_branch, ORIGIN_BASE.get())
        if waiting is not None:
            raise ValueError(f"{unfinished()}" + (f"\n{_conflict_help(waiting, origin_branch)}" if waiting.get("ready")
                                                  else ""))
        return _update(origin_folder, origin_branch, ORIGIN_BASE.get())
    except RuntimeError as e:
        # _update raises it only with everything as it was; a put_back cut off halfway can be done again
        raise ValueError(f"the branch wasn't changed: {e}" if action == "update" else
                         f"it couldn't {action.replace('_', ' ')} the update: {e}. Try it again") from e


def _update(origin_folder: str, origin_branch: str, base: str | None) -> str:
    from modulus.core.git.worktree import snapshot_working_tree

    root = workspace()
    for name, what in UNDER_WAY.items():
        if (root / _out("rev-parse", "--git-path", name)).exists():
            raise ValueError(f"a git {what} is under way in the worktree: finish it or end it with "
                             f"`git {what} --abort`, then call update_branch")
    found = git(origin_folder, "rev-parse", "--verify", f"{origin_branch}^{{commit}}")
    if found.returncode != 0:
        raise ValueError(f"couldn't find {origin_branch} in {origin_folder}: {found.stderr.strip()}")
    origin, head = found.stdout.strip(), _out("rev-parse", "HEAD")
    if is_ancestor(root, origin, head):
        return f"Nothing to do: the branch already has everything on {origin_branch} ({origin[:10]})."
    if base:
        # The merge step puts the snapshot on the origin branch too: where that conflicts, an updated branch couldn't land
        person = merge_trees(root, base, origin)
        if person is not None and person.conflicts:
            raise ValueError(f"the person's own uncommitted files, which this worktree started from, conflict with "
                             f"commits made to {origin_branch} since: {', '.join(person.conflicts)}. Only they can settle "
                             f"that, in their checkout. Nothing was changed: go on without the update, and say so in "
                             f"your answer")

    state = tree_state()
    work = snapshot_working_tree(str(root))            # a child of HEAD, with the uncommitted and new files
    merged, committed = merge_trees(root, work, origin), merge_trees(root, head, origin)
    if merged is None or committed is None:
        raise ValueError("git couldn't merge them without touching the files (that needs git 2.38 or later, and a "
                         "common history). Nothing was changed")
    if is_ancestor(root, head, origin):
        tip = origin
    else:
        # Where the branch's commits conflict, this one has the origin's version, and how it's settled is uncommitted work
        tree = with_versions_of(root, committed.tree, origin, committed.conflicts)
        tip = commit_tree(root, tree, [head, origin], f"Merge {origin_branch} into {_branch() or 'this branch'}")
    waiting = {"head": head, "work": work, "origin": origin, "tree": merged.tree, "files": merged.conflicts,
               "notes": merged.notes}
    fork = _out("merge-base", work, origin)
    names = _names("diff", "--name-only", "--no-renames", "-z", fork, origin)
    rewind.keep(work, names)
    for name in merged.conflicts:
        rewind.record(root / name)      # settling a conflict changes the file: /undo needs it from before the markers
    was = {name: rewind.file_hash(root / name) for name in names}
    _drop_stale_refs()
    # Written first, so an update cut off halfway can be put back too
    _remember(waiting)
    if root in baselines:
        _before_update[root] = baselines[root]
    try:
        _switch(work, merged.tree, (head, tip), f"update_branch: {origin_branch} at {origin[:10]}")
        rewind.on_new_base(names, fork, origin, was)
        told = _move_baseline(origin, state)
        _remember({**waiting, "ready": True})
    except RuntimeError as e:
        files = _out("rev-parse", f"{snapshot_working_tree(str(root))}^{{tree}}")
        if _out("rev-parse", "HEAD") != head or files != _out("rev-parse", f"{work}^{{tree}}"):
            raise ValueError(f"the update was cut off ({e}). {CUT_OFF}") from e
        rewind.give_back(work)
        _done(waiting)
        raise

    for whose, side, other in (("your own change", work, origin), (f"what {origin_branch} changed", origin, work)):
        dropped = {what: files for what, files in left_out(root, other, merged.tree, fork, side).items()
                   if not {*files} & {*merged.conflicts}}
        if dropped:
            back = shlex.join(name for files in dropped.values() for name in files)
            told = (f"This repository's merge settings left part of {whose} out of your branch: {', '.join(dropped)}. It "
                    f"lands on {origin_branch} like that. Unless that's right, put it back: `git diff {fork[:12]} "
                    f"{side[:12]} -- {back}` shows it.\n\n{told}")
    brought = _count(int(_out("rev-list", "--count", f"{head}..{origin}")), "commit")
    head_line = f"The branch now has {origin_branch} at {origin[:10]} ({brought}, {_count(len(names), 'file')})."
    if merged.conflicts:
        return "\n\n".join(part for part in (
            f"{head_line} {_count(len(merged.conflicts), 'file')} in conflict, for you to settle:",
            _conflict_help(waiting, origin_branch), told) if part)
    _done(waiting)
    uncommitted = " Your uncommitted work is still there, uncommitted." if _out("status", "--porcelain") else ""
    return "\n\n".join(part for part in (
        f"{head_line} No conflicts.{uncommitted} Read files again before editing them, and run the related tests.",
        told) if part)


def _done(waiting: dict[str, Any]) -> None:
    _out("update-ref", "-d", _ref())
    rewind.forget_kept(waiting["work"])
    _before_update.pop(workspace(), None)


def _finish(waiting: dict[str, Any], origin_branch: str) -> str:
    root = workspace()
    if not waiting.get("ready"):
        raise ValueError(CUT_OFF)
    marked = _with_markers(waiting)
    if marked:
        raise ValueError(f"conflict markers are left in {', '.join(marked)}: settle them, then finish")
    for name in waiting["files"]:
        rewind.wrote(root / name)       # also when a command settled it, which isn't recorded as modulus's own write
    _done(waiting)
    return (f"Finished: the branch has {origin_branch} at {waiting['origin'][:10]}, and how you settled the conflicts is "
            f"part of your uncommitted change, which the flow commits. Run the related tests.")


def _put_baseline_back(origin_branch: str, base: str | None, state: str) -> None:
    """The baseline from before the update, or for a later request, one for the branch as it is now (put back)."""
    root = workspace()
    now, before = baselines.get(root), _before_update.get(root)
    if now is None:
        return
    if before is not None and before.get("at") == now.get("at"):
        baselines[root] = before
        return
    # As for a request that carries on from unmerged work: all of it counts as the change
    snapshot = work_start(root, origin_branch, base)
    again = {key: value for key, value in now.items() if key not in (*RESULTS, "began")}
    again.update(snapshot=snapshot, state=f"commit:{snapshot}", untracked=[])
    if now.get("start") == state:
        again["start"] = tree_state()
    baselines[root] = again


def _put_back(waiting: dict[str, Any], origin_branch: str, base: str | None) -> str:
    from modulus.core.git.worktree import snapshot_working_tree

    root, state = workspace(), tree_state()
    now, head = snapshot_working_tree(str(root)), _out("rev-parse", "HEAD")
    aside = ""
    if _out("rev-parse", f"{now}^{{tree}}") not in (waiting["tree"], _out("rev-parse", f"{waiting['work']}^{{tree}}")):
        _out("update-ref", f"{SET_ASIDE}{_branch() or 'detached'}/{now[:10]}", now)
        aside = f" What you had changed since the update is kept in commit {now[:10]} (`git show {now[:10]}:<file>`)."
    _switch(now, _out("rev-parse", f"{waiting['work']}^{{tree}}"), (head, waiting["head"]), "update_branch: put back")
    rewind.give_back(waiting["work"])
    _put_baseline_back(origin_branch, base, state)
    _done(waiting)
    return (f"Put back: the branch and its files are as they were before the update, uncommitted work included.{aside} "
            f"Read files again before editing them.")


def _drop_stale_refs() -> None:
    """Remove what updates of branches that are gone left behind."""
    root = workspace()
    branches = set(git(root, "for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").stdout.splitlines())
    for prefix in (WAITING, SET_ASIDE):
        for ref in git(root, "for-each-ref", "--format=%(refname)", prefix).stdout.splitlines():
            name = ref.removeprefix(prefix)
            name = name.rpartition("/")[0] if prefix == SET_ASIDE else name
            if name not in branches and not name.startswith("detached"):
                if prefix == WAITING:
                    rewind.forget_kept(json.loads(_out("log", "-1", "--format=%B", ref, "--"))["work"])
                git(root, "update-ref", "-d", ref)
