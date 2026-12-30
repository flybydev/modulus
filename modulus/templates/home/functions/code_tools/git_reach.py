# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
How far a git command reaches from the worktree it runs in. The worktrees of a repository share its refs, settings and
stored objects, so a command that changes those changes them for the person and every other session too. `reach` knows
the commands that only read and those that change only this worktree (its files, its index, the branch it's on, and new
objects nothing points to); any other, one git adds later or an alias included, counts as reaching beyond it.
"""
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Literal

Reach = Literal["reads", "here", "beyond"]

_READS = frozenset("""
    annotate blame cat-file check-attr check-ignore check-mailmap check-ref-format cherry column count-objects describe
    diff diff-files diff-index diff-pairs diff-tree fmt-merge-msg for-each-ref get-tar-commit-id grep help
    log ls-files ls-remote ls-tree merge-base name-rev patch-id range-diff request-pull rev-list rev-parse shortlog show
    show-branch show-index show-ref status stripspace var verify-commit verify-pack verify-tag version whatchanged
""".split())
# `stash` is here as what changes the stash is refused before anyone is asked (shell._refuse_denied)
_HERE = frozenset("""
    add am apply archive bugreport checkout-index cherry-pick clean clone commit commit-tree diagnose
    fast-export format-patch hash-object interpret-trailers mailinfo mailsplit merge-file merge-index merge-octopus
    merge-one-file merge-ours merge-recursive merge-recursive-ours merge-recursive-theirs merge-resolve merge-subtree
    merge-tree mergetool mktag mktree mv read-tree reset restore revert rm stage stash unpack-file update-index write-tree
""".split())
# Those with a first word that says what they do, and the words that only read ("" for none)
_READING_WORDS = {
    "bundle": {"list-heads", "verify"},
    "notes": {"", "get-ref", "list", "show"},
    "refs": {"exists", "list", "verify"},
    "rerere": {"diff", "remaining", "status"},
    "sparse-checkout": {"check-rules", "list"},
    "submodule": {"", "status", "summary"},
    "worktree": {"list"},
}
# Text only running the command fills in, which can be an option: a variable, a substitution, a brace list. For `search`,
# like the one in shell_read.py: a list is found by its last {
_UNREAD = re.compile("\\$[\\w{(@*]|`|\\{[^{}]*,|\ue000(?!\ue002)")

# Options of `branch` and `tag` that only say what to list and how. With one of the first, names are what to look for
# and not what to make
_LISTS = {"--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at"}
_LISTS_HOW = {"--all", "--remotes", "--show-current", "--sort", "--format", "--column", "--no-column", "--color",
              "--no-color", "--abbrev", "--no-abbrev", "--ignore-case", "--omit-empty", "--verbose", "--quiet"}

_CONFIG_GETS = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color", "--get-colorbool", "--list", "-l"}
_CONFIG_HOW = {"--global", "--system", "--local", "--worktree", "--show-origin", "--show-scope", "--show-names", "--null",
               "-z", "--name-only", "--includes", "--no-includes", "--type", "--bool", "--int", "--bool-or-int", "--path",
               "--expiry-date", "--default", "--file", "-f", "--blob", "--all", "--regexp", "--url", "--value",
               "--fixed-value"}
_CONFIG_VALUES = {"--type", "--default", "--file", "-f", "--blob", "--url", "--value"}

_CHECKOUT_FILES = {"--ours", "--theirs", "--patch", "--pathspec-from-file"}
_CHECKOUT_HOW = _CHECKOUT_FILES | {"--detach", "--force", "--quiet", "--progress", "--no-progress", "--merge", "--overlay",
                                   "--no-overlay", "--no-guess", "--pathspec-file-nul", "--ignore-skip-worktree-bits",
                                   "--conflict"}

# The options of these that keep them in the worktree. Git takes any option shortened (--au for --autostash), so one that
# isn't here counts as reaching beyond it: --autostash can leave edits in the stash, --update-refs moves other branches,
# --exec runs any command, and --shared, --template and --separate-git-dir change the .git all worktrees share
_MERGE_HOW = {"--abort", "--continue", "--quit", "--commit", "--no-commit", "--ff", "--no-ff", "--ff-only", "--squash",
              "--no-squash", "--edit", "--no-edit", "--message", "--file", "--into-name", "--strategy", "--strategy-option",
              "--stat", "--no-stat", "--log", "--no-log", "--quiet", "--verbose", "--signoff", "--no-signoff", "--cleanup",
              "--verify", "--no-verify", "--allow-unrelated-histories", "--no-autostash", "--gpg-sign", "--no-gpg-sign",
              "--progress", "--no-progress", "--verify-signatures", "--no-verify-signatures"}
_MERGE_VALUES = {"-m", "--message", "-F", "--file", "-s", "--strategy", "-X", "--strategy-option", "--into-name",
                 "--cleanup"}
_REBASE_HOW = {"--abort", "--continue", "--skip", "--quit", "--edit-todo", "--show-current-patch", "--onto", "--root",
               "--keep-base", "--interactive", "--merge", "--apply", "--strategy", "--strategy-option", "--rebase-merges",
               "--no-rebase-merges", "--autosquash", "--no-autosquash", "--no-autostash", "--no-update-refs", "--force-rebase",
               "--no-ff", "--fork-point", "--no-fork-point", "--empty", "--keep-empty", "--no-keep-empty", "--quiet",
               "--verbose", "--stat", "--no-stat", "--signoff", "--verify", "--no-verify", "--gpg-sign", "--no-gpg-sign",
               "--committer-date-is-author-date", "--reset-author-date", "--ignore-whitespace", "--whitespace"}
_REBASE_VALUES = {"--onto", "-s", "--strategy", "-X", "--strategy-option", "--empty", "--whitespace"}
_FSCK_HOW = {"--tags", "--root", "--unreachable", "--cache", "--no-reflogs", "--full", "--no-full", "--strict", "--verbose",
             "--dangling", "--no-dangling", "--connectivity-only", "--progress", "--no-progress", "--name-objects"}


def reach(args: list[str], root: Path) -> Reach:
    """How far `git <args>` reaches, from its subcommand on. `root` is the worktree, whose branches a name is held to."""
    if not args:
        return "reads"    # `git --version`, or its help
    command, rest = args[0], args[1:]
    if command in _READS:
        return "reads"
    if command in _HERE:
        return "here"
    if command == "bisect":
        return _bisect(rest, root)    # what `bisect run` is given may hold any text
    options = rest[:rest.index("--")] if "--" in rest else rest
    if any(_UNREAD.search(word) for word in options):
        return "beyond"
    if command in _READING_WORDS:
        return "reads" if (rest[0] if rest else "") in _READING_WORDS[command] else "beyond"
    check = _CHECKS.get(command)
    return check(rest, root) if check else "beyond"


def _name(option: str) -> str:
    return option.partition("=")[0]


def _split(args: list[str], values: set[str]) -> tuple[list[str], list[str]]:
    """The options before a --, and the other words. `values` are options whose value is the next word."""
    flags: list[str] = []
    names: list[str] = []
    words = iter(args)
    for word in words:
        if word == "--":
            names += words
        elif word.startswith("-") and word != "-":
            flags.append(word)
            if word in values:
                next(words, None)
        else:
            names.append(word)
    return flags, names


def _short(flags: list[str]) -> set[str]:
    """The letters of the one-letter options (-av is a and v)."""
    return {letter for flag in flags if not flag.startswith("--") for letter in flag[1:]}


def _long(flags: list[str]) -> set[str]:
    return {_name(flag) for flag in flags if flag.startswith("--")}


def _lists(letters: str, listing: str) -> Callable[[list[str], Path], Reach]:
    """For a command that lists or changes. `letters` only list, and `listing` are those of them that names may follow."""
    def check(args: list[str], _root: Path) -> Reach:
        flags, names = _split(args, {"--sort", "--format"})
        only_lists = _long(flags) <= _LISTS | _LISTS_HOW and _short(flags) <= set(letters)
        named = not names or _long(flags) & _LISTS or _short(flags) & set(listing)
        return "reads" if only_lists and named else "beyond"
    return check


def _remote(args: list[str], _root: Path) -> Reach:
    words = [arg for arg in args if arg not in ("-v", "--verbose")]
    return "reads" if not words or words[0] in ("show", "get-url") else "beyond"


def _config(args: list[str], _root: Path) -> Reach:
    flags, names = _split(args, _CONFIG_VALUES)
    if not {_name(flag) for flag in flags} <= _CONFIG_GETS | _CONFIG_HOW:
        return "beyond"
    # `config user.name` reads it, `config user.name x` sets it, and `config edit` has no dot
    reads = {_name(flag) for flag in flags} & _CONFIG_GETS or names[:1] in (["get"], ["list"]) or (
        len(names) == 1 and "." in names[0])
    return "reads" if reads else "beyond"


def _reflog(args: list[str], _root: Path) -> Reach:
    return "beyond" if {"expire", "delete", "drop", "write"} & set(args) else "reads"


def _symbolic_ref(args: list[str], _root: Path) -> Reach:
    flags, names = _split(args, set())
    reads = set(flags) <= {"-q", "--quiet", "--short", "--recurse", "--no-recurse"} and len(names) == 1
    return "reads" if reads else "beyond"


def _fsck(args: list[str], _root: Path) -> Reach:
    return "reads" if _long(_split(args, set())[0]) <= _FSCK_HOW else "beyond"    # --lost-found writes in .git


def _init(args: list[str], _root: Path) -> Reach:
    flags, _ = _split(args, {"-b", "--initial-branch"})
    return "here" if {_name(flag) for flag in flags} <= {"-q", "--quiet", "-b", "--initial-branch"} else "beyond"


def _merge(args: list[str], _root: Path) -> Reach:
    return "here" if _long(_split(args, _MERGE_VALUES)[0]) <= _MERGE_HOW else "beyond"


def _rebase(args: list[str], _root: Path) -> Reach:
    flags, names = _split(args, _REBASE_VALUES)
    # The rest of -s, -X, -S and -C is their value
    runs = "x" in _short([flag for flag in flags if flag[:2] not in ("-s", "-X", "-S", "-C")])
    # A second name is a branch to go to and move
    stays = _long(flags) <= _REBASE_HOW and not runs and len(names) <= ("--root" not in flags)
    return "here" if stays else "beyond"


def _bisect(args: list[str], root: Path) -> Reach:
    """`bisect reset <branch>` goes to that branch, and `bisect replay` takes what it does from a file."""
    word = args[0] if args else ""
    if word.startswith("-") or word == "replay" or _UNREAD.search(word):
        return "beyond"
    leaves = word == "reset" and any(_UNREAD.search(name) or _is_branch(name, root) for name in args[1:])
    return "beyond" if leaves else "here"


def _switch(args: list[str], _root: Path) -> Reach:
    flags, _ = _split(args, set())
    detaches = "--detach" in flags or "d" in _short(flags)
    return "here" if detaches and _long(flags) <= {"--detach", "--quiet"} and _short(flags) <= set("dq") else "beyond"


def _checkout(args: list[str], root: Path) -> Reach:
    """Files and a commit are this worktree's. Another branch isn't: what's committed next moves it, or it's made."""
    flags, names = _split(args, {"--conflict", "--pathspec-from-file"})
    if not _long(flags) <= _CHECKOUT_HOW or not _short(flags) <= set("dfmpq23"):
        return "beyond"
    if "--detach" in flags or _long(flags) & _CHECKOUT_FILES or _short(flags) & set("dp23"):
        return "here"
    if "--" in args:
        if args[-1] != "--":
            return "here"
    elif len(names) != 1:
        return "here"    # nothing, or a commit and files
    return "beyond" if any(_is_branch(name, root) for name in names) else "here"


def _is_branch(name: str, root: Path) -> bool:
    """Whether `git checkout <name>` goes to a branch, or makes the one a remote has."""
    if name == "-" or re.search(r"@\{(?!\d)", name):
        return True    # the branch before this one, or an upstream
    if name in ("HEAD", "@"):
        return False
    try:
        found = subprocess.run(["git", "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes"],
                               cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, ValueError, subprocess.SubprocessError):
        return True
    # In any letter case, as on a disk that doesn't tell them apart `MAIN` is `main`
    wanted = name.casefold()
    refs = found.stdout.casefold().splitlines()
    return found.returncode != 0 or any(
        ref == f"refs/heads/{wanted}" or (ref.startswith("refs/remotes/") and ref.endswith(f"/{wanted}")) for ref in refs)


_CHECKS: dict[str, Callable[[list[str], Path], Reach]] = {
    "branch": _lists("ailqrv", "l"),
    "checkout": _checkout,
    "config": _config,
    "fsck": _fsck, "fsck-objects": _fsck,
    "init": _init, "init-db": _init,
    "merge": _merge,
    "rebase": _rebase,
    "reflog": _reflog,
    "remote": _remote,
    "replace": _lists("l", "l"),
    "switch": _switch,
    "symbolic-ref": _symbolic_ref,
    "tag": _lists("ilnv0123456789", "lnv"),
}
