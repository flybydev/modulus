# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What merging two commits gives, worked out with `git merge-tree` (git 2.38 and later): no checkout, index or branch
is touched. With an older git these say they can't tell, and callers go on without them.
"""

import os
import re
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from modulus.core.git.run import git, git_bytes, git_out

_TRAILER = re.compile(r"(Co-authored|Signed-off)-by: .+", re.IGNORECASE)


class CheckUnfinished(Exception):
    """
    For the `verify` of merge_flow_branch to raise, with why, when it couldn't tell whether the change is good (a check
    ran out of time on a busy machine): neither a pass nor a failure.
    """


@dataclass
class Merged:
    """A merge's files as a git tree, conflict markers included, with the files in conflict and git's words on each."""
    tree: str
    conflicts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def merge_trees(folder: str | Path, ours: str, theirs: str, base: str | None = None,
                config: list[str] | None = None) -> Merged | None:
    """
    `theirs` merged into `ours`, or None when git can't do it (an older git, no common history). With `base`, a commit,
    what's merged is the change from it to `theirs` (git 2.40 and later). `config` has options for git itself.
    """
    done = git(folder, *(config or []), "merge-tree", "--write-tree", "--name-only", "--messages", "-z",
               *([f"--merge-base={base}"] if base else []), ours, theirs)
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
        git_out(folder, "read-tree", tree, env=env)
        for name in names:
            listed = git_out(folder, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", commit, "--", name)
            git_out(folder, "update-index", "--force-remove", "--", name, env=env)
            if listed:
                mode, _, sha = listed.partition("\t")[0].split()
                git_out(folder, "update-index", "--add", "--cacheinfo", mode, sha, name, env=env)
        return git_out(folder, "write-tree", env=env)


def commit_tree(folder: str | Path, tree: str, parents: list[str], message: str, by: dict[str, str] | None = None) -> str:
    """A new commit of `tree`, on no branch. `by` names its author and committer, as git's environment does."""
    who = {f"GIT_{role}_{what}": os.environ.get(f"GIT_{role}_{what}", value) for role in ("AUTHOR", "COMMITTER")
           for what, value in (("NAME", "Modulus"), ("EMAIL", "modulus@local"))}
    onto = [arg for parent in parents for arg in ("-p", parent)]
    return git_out(folder, "commit-tree", tree, *onto, "-m", message, env={**who, **(by or {})})


def joined_message(messages: list[str]) -> str:
    """One commit message for several commits: the first one's, the other subjects listed, and everyone's trailers."""
    if len(messages) == 1:
        return messages[0]
    trailers = dict.fromkeys(line for message in messages for line in message.splitlines() if _TRAILER.fullmatch(line))
    first = "\n".join(line for line in messages[0].splitlines() if line not in trailers).strip()
    also = "Also:\n" + "\n".join(f"- {message.splitlines()[0]}" for message in messages[1:])
    return "\n\n".join(part for part in (first, also, "\n".join(trailers)) if part)


def files_added(folder: str, head: str, target: str) -> list[Path]:
    """The files merging `target` onto `head` creates in the checkout (not ones already there, which git ignores)."""
    added = git_bytes(folder, "diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", f"{head}...{target}")
    paths = [Path(folder) / os.fsdecode(name) for name in added.stdout.split(b"\0") if name]
    return [path for path in paths if not os.path.lexists(path)]


def without_empty_commits(worktree: str, head: str) -> str:
    """
    The tip of the commits picked onto `head` in `worktree`, a throwaway one, made again without those that change
    nothing: `head` has their change already. As they are when none does, and when that's all of them: whether such work
    has landed is for already_on to say, which it was asked before.
    """
    tip = git(worktree, "rev-parse", "HEAD").stdout.strip()
    before, kept = git(worktree, "rev-parse", f"{head}^{{tree}}").stdout.strip(), []
    log = git(worktree, "log", "--reverse", "--format=%H %T", f"{head}..{tip}").stdout.splitlines()
    for commit, tree in map(str.split, log):
        if tree != before:
            kept.append(commit)
        before = tree
    if not kept or len(kept) == len(log):
        return tip
    git(worktree, "reset", "-q", "--hard", head)
    if git(worktree, "-c", "user.name=modulus", "-c", "user.email=modulus@localhost", "cherry-pick",
           *kept).returncode == 0:
        return git(worktree, "rev-parse", "HEAD").stdout.strip()
    git(worktree, "cherry-pick", "--abort")
    git(worktree, "reset", "-q", "--hard", tip)
    return tip


def is_ancestor(folder: str | Path, older: str, newer: str) -> bool:
    return git(folder, "merge-base", "--is-ancestor", older, newer).returncode == 0


def work_start(folder: str | Path, origin_branch: str, base: str | None, tip: str = "HEAD") -> str:
    """
    The commit to compare `tip` (the branch checked out in `folder`) with to see only its own work. That's where it left
    `origin_branch`, or the snapshot it started from (`base`); once the origin branch was merged into it, what that
    brought is in this commit too, so it doesn't pass for the branch's work.
    """
    common = git(folder, "merge-base", origin_branch, tip).stdout.strip()
    if not base:
        return common or origin_branch
    if not common or is_ancestor(folder, common, base):
        return base
    merged = merge_trees(folder, base, common)
    if merged is None or merged.conflicts:
        return base
    return commit_tree(folder, merged.tree, [base, common], "modulus: where this branch's own work starts")


def _drivers(folder: str | Path) -> list[str]:
    """The merge drivers that settle by themselves what both sides changed: git's own `union`, and the configured ones."""
    found = git(folder, "config", "--name-only", "--get-regexp", r"^merge\..*\.driver$").stdout.splitlines()
    return list(dict.fromkeys(["union", *(name[len("merge."):-len(".driver")] for name in found)]))


def _strict_merges(folder: str | Path) -> list[str]:
    """
    Options for git that make a merge a proof: where both sides changed the same lines it's a conflict, whatever the
    repository sets up to settle that by itself. A driver that keeps our side would make any change look landed.
    """
    return ["-c", "merge.renormalize=false",
            *(arg for name in _drivers(folder) for arg in ("-c", f"merge.{name}.driver=false"))]


def _lines(text: bytes) -> Counter[bytes]:
    return Counter(filter(bytes.strip, text.split(b"\n")))


def _short(was: Counter[bytes], work: Counter[bytes], theirs: Counter[bytes], there: Counter[bytes]) -> Counter[bytes]:
    """The lines of the change from `was` to `work` that `there` hasn't followed, when the other side has `theirs`."""
    # As often as in the change alone, or as it makes it on top of the other side's: either has all of the change
    enough = {line: (work[line], theirs[line] + work[line] - was[line]) for line in was | work}
    return +Counter({line: min(often) - there[line] if work[line] > was[line] else there[line] - max(often)
                     for line, often in enough.items() if work[line] != was[line]})


def left_out(folder: str | Path, head: str, landed: str, start: str, tip: str, into: str = "") -> dict[str, list[str]]:
    """
    What a merge of the change from `start` to `tip` onto `head` left out of `landed` without a conflict, because the
    repository is set up so: a merge driver (`merge=ours`), or the mergeOptions of the branch `into`. For each such file,
    what to say of it, and its names. Merged in once more without those settings, a change that's all there makes no
    difference; where that conflicts, as after `merge=union`, or git is too old for it, its lines are counted (so
    rewriting them leaves them out). Lines `head` itself once had and then changed aren't left out.
    """
    def names(newer: str) -> dict[str, str]:
        """The files changed since `start`, each with its name in `newer`."""
        fields, found = iter(git(folder, "diff", "--name-status", "-M", "-z", start, newer).stdout.split("\0")), {}
        for status in filter(None, fields):
            old = next(fields)
            found[old] = next(fields) if status.startswith("R") else old
        return found

    def setting(*name: str) -> str:
        return git(folder, "config", "--get", ".".join(name)).stdout.strip()

    drivers, options, here, found = _drivers(folder), setting("branch", into, "mergeOptions"), names(head), {}
    # It fails on a file that isn't text, which has to be a conflict here: git gives up on the whole merge otherwise
    plain = (arg for name in drivers for arg in ("-c", f"merge.{name}.driver=git merge-file -q %A %O %B || exit 1"))
    again = merge_trees(folder, landed, tip, base=start, config=[*plain])
    unsure = {*again.conflicts} if again else set()
    stats = git(folder, "diff", "--numstat", "--no-renames", "-z", landed, again.tree).stdout.split("\0") if again else []
    missing = {name: max(int(n) if n.isdigit() else 0 for n in (added, deleted))
               for added, deleted, name in (row.split("\t", 2) for row in stats if row) if name not in unsure}
    for old, new in names(tip).items():
        other = here.get(old, old)
        name = new if new != old else other
        if again and name not in missing and not {old, new, other} & unsure:
            continue
        # As the merge saw it, or as it is now: the change, or the person's own files, may have another .gitattributes
        asked = [(git(folder, "check-attr", *at, "-z", "merge", "--", name).stdout + "\0\0").split("\0")[2]
                 for at in ([f"--source={head}"], [])]
        asked = [setting("merge", "default") if driver == "unspecified" else driver for driver in asked]
        by = next((f"merge={driver}" for driver in asked if driver in drivers), options and f"mergeOptions {options}")
        texts = [git_bytes(folder, "show", f"{commit}:{file}")
                 for commit, file in ((start, old), (tip, new), (head, other), (landed, name))]
        if not by or name not in missing and (again and texts[3].returncode != 0
                                              or texts[1].stdout in (texts[0].stdout, texts[3].stdout)):
            continue
        binary = any(b"\0" in text.stdout for text in texts)
        was, work, theirs, now = (_lines(text.stdout) for text in texts)
        lost = Counter() if binary else _short(was, work, theirs, now)
        if lost and lost.keys() <= _short(was, work, theirs, theirs).keys():
            before = git(folder, "--literal-pathspecs", "rev-list", "--first-parent", f"{start}..{head}", "--", other)
            seen = [git_bytes(folder, "show", f"{commit}:{other}") for commit in before.stdout.split()[:50]]
            had = [_short(was, work, theirs, _lines(text.stdout)) for text in seen if text.returncode == 0]
            if all(any(line not in short for short in had) for line in lost):
                continue
        count = missing.get(name, lost.total())
        if name in missing or count or (binary or was == work) and texts[2].stdout == texts[3].stdout:
            what = f"{count} line{'' if count == 1 else 's'}" if count else (
                "its contents, which aren't text" if binary else "the order or spacing of its lines")
            found[f"{name} ({by}, {what})"] = sorted({old, new})
    return found


def origins_left_out(folder: str | Path, head: str, landed: str, branch: str, into: str) -> tuple[str, dict[str, list[str]]]:
    """
    As left_out, for the origin branch's own changes up to `head`, and the commit they start from: what `landed` lacks of
    them because of merging `branch`, or of merging the origin branch into it before, and nobody put back since.
    """
    merges = git(folder, "rev-list", "--reverse", "--merges", "--parents", f"{head}..{branch}").stdout.splitlines()
    sides = [(ours, merge, theirs) for merge, ours, *others in map(str.split, merges) for theirs in others
             if is_ancestor(folder, theirs, head)]
    first, found = "", {}
    for ours, merge, theirs in [*sides, (branch, "", head)] if is_ancestor(folder, head, landed) else ():
        start = git(folder, "merge-base", ours, theirs).stdout.strip()
        gone = left_out(folder, ours, landed, start, head, "" if merge else into) if start else {}
        if merge and gone:
            # Only what that merge left out by itself: a conflict was settled by someone
            there, settled = left_out(folder, ours, merge, start, theirs), merge_trees(folder, ours, theirs)
            names = {name for files in there.values() for name in files} - {*(settled.conflicts if settled else [])}
            gone = {what: files for what, files in gone.items() if names & {*files}}
        first, found = first or (start if gone else ""), {**found, **gone}
    return first, found


def _same_change(folder: str | Path, one: tuple[str, str], other: tuple[str, str]) -> bool:
    """Whether the same lines are added and removed, between the same lines, from one commit to the other in both pairs."""
    def change(older: str, newer: str) -> list[str] | None:
        done = git(folder, "diff", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", older, newer)
        # Not where in the file, nor the names of its contents: files may differ elsewhere
        return ["@@" if line.startswith("@@") else line for line in done.stdout.split("\n")
                if not line.startswith("index ")] if done.returncode == 0 else None
    first = change(*one)
    return first is not None and first == change(*other)


def already_on(folder: str | Path, head: str, branch: str, base: str | None) -> bool:
    """
    Whether `head` has all of `branch`'s work already (it landed another way), so merging it would change nothing.
    With `base`, the snapshot the branch started from, that snapshot isn't its work. False whenever that can't be told.
    """
    def tree(commit: str) -> str:
        return git(folder, "rev-parse", f"{commit}^{{tree}}").stdout.strip()

    def names(older: str, newer: str) -> set[str] | None:
        done = git(folder, "diff", "--name-only", "--no-renames", "-z", older, newer)
        return set(done.stdout.split("\0")) - {""} if done.returncode == 0 else None

    config = _strict_merges(folder)
    if not base:
        merged = merge_trees(folder, head, branch, config=config)
        return merged is not None and not merged.conflicts and merged.tree == tree(head)
    try:
        start = work_start(folder, head, base, branch)
    except RuntimeError:
        return False
    merged = merge_trees(folder, head, branch, base=start, config=config)
    if merged is None or merged.conflicts or merged.tree != tree(head):
        return False
    common = git(folder, "merge-base", head, start).stdout.strip()
    work, persons = names(start, branch), names(common, start) if common else None
    if work is None or persons is None:
        return False
    if not work & persons:
        return True
    # Work that takes back something of the snapshot's leaves the file as `head` has it, when that something was never
    # committed. It isn't that when `head` itself made this very change, or when it adds nothing beside the snapshot
    if _same_change(folder, (f"{head}^", head), (start, branch)):
        return True
    merged, without = merge_trees(folder, head, branch, config=config), merge_trees(folder, head, base, config=config)
    return (merged is not None and without is not None and not merged.conflicts and not without.conflicts
            and merged.tree == without.tree)


def landed_by_hand(folder: str | Path, origin_branch: str, since: str) -> bool:
    """
    Whether commits made in the worktree `folder` after `since` are on `origin_branch` already: a branch with nothing
    left to merge because someone merged it, not because it changed nothing. Told from the worktree's reflog.
    """
    log = git(folder, "log", "-g", "--format=%H%x1f%gs", "HEAD", "--")
    made = [sha for sha, _, how in (line.partition("\x1f") for line in log.stdout.splitlines()) if how.startswith("commit")]
    return any(is_ancestor(folder, sha, origin_branch) and not is_ancestor(folder, sha, since) for sha in made)
