# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What merging two commits gives, worked out with `git merge-tree` (git 2.38 and later): no checkout, index or branch
is touched. With an older git these say they can't tell, and callers go on without them.
"""

import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path


def git(folder: str | Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, errors="surrogateescape",
                          env={**os.environ, **env} if env else None)


@dataclass
class Merged:
    """A merge's files as a git tree, conflict markers included, with the files in conflict and git's words on each."""
    tree: str
    conflicts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def merge_trees(folder: str | Path, ours: str, theirs: str) -> Merged | None:
    """`theirs` merged into `ours`, or None when git can't do it (an older git, no common history)."""
    done = git(folder, "merge-tree", "--write-tree", "--name-only", "--messages", "-z", ours, theirs)
    if done.returncode not in (0, 1) or not done.stdout:
        return None
    tree, *rest = done.stdout.split("\0")
    if done.returncode == 0:
        return Merged(tree)
    split = rest.index("") if "" in rest else len(rest)
    merged = Merged(tree, conflicts=rest[:split])
    # Then, for each message: how many paths it's about, the paths, its kind, and its text
    rest = rest[split + 1:]
    while rest and rest[0].isdigit():
        count = int(rest[0])
        kind, text = (rest[count + 1:count + 3] + ["", ""])[:2]
        if kind.startswith("CONFLICT"):
            merged.notes.append(text.strip())
        rest = rest[count + 3:]
    return merged


def with_versions_of(folder: str | Path, tree: str, commit: str, names: list[str]) -> str:
    """`tree` with the files `names` as `commit` has them (gone, when it doesn't)."""
    if not names:
        return tree
    with tempfile.TemporaryDirectory(prefix="modulus-idx-") as scratch:
        env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}

        def run(*args: str) -> str:
            done = git(folder, *args, env=env)
            if done.returncode != 0:
                raise RuntimeError(done.stderr.strip() or f"git {args[0]} failed")
            return done.stdout
        run("read-tree", tree)
        for name in names:
            listed = run("--literal-pathspecs", "ls-tree", "-z", "--full-tree", commit, "--", name).strip("\0")
            run("update-index", "--force-remove", "--", name)
            if listed:
                mode, _, sha = listed.partition("\t")[0].split()
                run("update-index", "--add", "--cacheinfo", mode, sha, name)
        return run("write-tree").strip()


def commit_tree(folder: str | Path, tree: str, parents: list[str], message: str) -> str:
    """A new commit of `tree`, on no branch."""
    who = {f"GIT_{role}_{what}": os.environ.get(f"GIT_{role}_{what}", value) for role in ("AUTHOR", "COMMITTER")
           for what, value in (("NAME", "Modulus"), ("EMAIL", "modulus@local"))}
    made = git(folder, "commit-tree", tree, *[arg for parent in parents for arg in ("-p", parent)], "-m", message,
               env=who)
    if made.returncode != 0:
        raise RuntimeError(made.stderr.strip() or "git commit-tree failed")
    return made.stdout.strip()


def is_ancestor(folder: str | Path, older: str, newer: str) -> bool:
    return git(folder, "merge-base", "--is-ancestor", older, newer).returncode == 0


def work_start(folder: str | Path, origin_branch: str, base: str | None) -> str:
    """
    The commit to compare the branch checked out in `folder` with to see only its own work. That's where it left
    `origin_branch`, or the snapshot it started from (`base`); once the origin branch was merged into it, what that
    brought is in this commit too, so it doesn't pass for the branch's work.
    """
    common = git(folder, "merge-base", origin_branch, "HEAD").stdout.strip()
    if not base:
        return common or origin_branch
    if not common or is_ancestor(folder, common, base):
        return base
    merged = merge_trees(folder, base, common)
    if merged is None or merged.conflicts:
        return base
    return commit_tree(folder, merged.tree, [base, common], "modulus: where this branch's own work starts")


def already_on(folder: str | Path, head: str, branch: str, base: str | None) -> bool:
    """
    Whether `head` has all of `branch`'s work already (it landed another way), so merging it would change nothing.
    With `base`, the snapshot the branch started from, that snapshot isn't its work.
    """
    merged = merge_trees(folder, head, branch)
    if merged is None or merged.conflicts:
        return False
    without = merge_trees(folder, head, base) if base else Merged(git(folder, "rev-parse", f"{head}^{{tree}}").stdout.strip())
    return without is not None and not without.conflicts and merged.tree == without.tree


def landed_by_hand(folder: str | Path, origin_branch: str, since: str) -> bool:
    """
    Whether commits made in the worktree `folder` after `since` are on `origin_branch` already: a branch with nothing
    left to merge because someone merged it, not because it changed nothing. Told from the worktree's reflog.
    """
    log = git(folder, "log", "-g", "--format=%H%x1f%gs", "HEAD", "--")
    made = [sha for sha, _, how in (line.partition("\x1f") for line in log.stdout.splitlines()) if how.startswith("commit")]
    return any(is_ancestor(folder, sha, origin_branch) and not is_ancestor(folder, sha, since) for sha in made)
