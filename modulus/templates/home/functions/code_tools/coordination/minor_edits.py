# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
The small edits the coordinator makes to the repository itself, without a worker: documentation, the project's version,
and notes git ignores. Never code.

It works in the checkout its workers' merges land in, where an uncommitted change gets in their way. So an edit to a
file git has and its commit are one step, made while holding the lock a merge takes: none can start in between, and
while one is queued or running the edit is refused. A commit that fails puts the file back.
"""

import json
import os
import re
import subprocess
import time
import tomllib
from collections.abc import Callable
from contextlib import ExitStack
from difflib import SequenceMatcher
from pathlib import Path

from code_tools.editing import files
from code_tools.git import rewind
from code_tools.git.change_since import is_test_file
from code_tools.git.commit_step import _coauthor_trailer_args, _commit_rules, _recent_subjects, _usable_commit_message
from code_tools.git.held_back import _secret_line
from code_tools.state import _NOT_NOTES, SENSITIVE, _is_git, _read, _run, _stop_flag, _var, git_ignores, workspace
from modulus.core.git.worktree import _git_merge_lock, _git_until_stopped
from modulus.core.resources.agent import Stopped
from modulus.core.resources.llm.messages import ToolOutput

# What it may edit when COORDINATOR_EDITS in [vars] doesn't say otherwise
EDITS = "docs, version, notes"
KINDS = {"docs": "documentation", "version": "the project's version", "notes": "Markdown notes that git ignores"}
# The most lines one edit of a file in git may change; a line that's replaced counts once
MAX_LINES = 20
# Commit hooks can take a while (seconds)
COMMIT_TIMEOUT = 300

# Text only: a docs folder has code and configuration in it too
_TEXT = {".md", ".markdown", ".rst", ".txt", ".adoc", ".org"}
_CONFIG_TEXT = re.compile(r"(requirements|constraints|cmakelists).*\.txt$", re.IGNORECASE)
# Without an ending only in capitals: scripts/changelog is a script
_CHANGELOG = re.compile(r"CHANGELOG|CHANGES|(?i:changelog|changes)\.(?i:md|markdown|rst|txt|adoc|org)")
# Files and folders that tell agents what to do: changing one changes how every later agent works here
_AGENT_FILES = {"AGENTS.md", "AGENTS.override.md", "CLAUDE.md", "CLAUDE.local.md", "GEMINI.md", "SKILL.md"}
_AGENT_FOLDERS = {"skill", "skills", "prompt", "prompts"}
# Where coding agents keep more of them, though in a docs folder these are pages on the subject
_MORE_AGENT_FOLDERS = {"agents", "commands"}
_TEST_FOLDERS = {"test", "tests", "__tests__", "testdata", "fixtures"}

# Where each file has the project's version
VERSIONS = {"pyproject.toml": (("project", "version"), ("tool", "poetry", "version")),
            "Cargo.toml": (("package", "version"), ("workspace", "package", "version")),
            "package.json": (("version",),)}
_VERSION = re.compile(r"v?\d[\w.+!-]*")


def allowed_kinds() -> list[str]:
    value = _var("COORDINATOR_EDITS", keep_empty=True)
    chosen = re.findall(r"\w+", EDITS if value is None else value.lower())
    return [kind for kind in KINDS if kind in chosen]


def _may(kinds: list[str]) -> str:
    return " and ".join(filter(None, [", ".join(KINDS[k] for k in kinds[:-1]), *(KINDS[k] for k in kinds[-1:])]))


def _named(file: Path) -> tuple[str | None, str]:
    """What kind of file its name and folders make it ("docs" also for notes), or None with why it's off limits."""
    root = workspace()
    if root not in file.parents:
        return None, "it's outside the workspace"
    rel = file.relative_to(root)
    folders = {part.casefold() for part in rel.parts[:-1]}
    if SENSITIVE.search(rel.as_posix()):
        return None, "it may hold secrets"
    if any(part.startswith(".") for part in rel.parts):
        return None, "hidden files and folders hold configuration"
    if folders & set(_NOT_NOTES):
        return None, "it's in a folder of dependencies or build output"
    # In a docs folder, agents.md is a page about agents
    if (file.name in _AGENT_FILES or folders & _AGENT_FOLDERS or "docs" not in folders and (
            folders & _MORE_AGENT_FOLDERS or file.name.casefold() in {name.casefold() for name in _AGENT_FILES})):
        return None, "it tells agents how to work"
    if folders & _TEST_FOLDERS or is_test_file(rel.as_posix()):
        return None, "it's part of the tests"
    if file.name in VERSIONS:
        return "version", ""
    if (file.suffix.lower() == ".md" or _CHANGELOG.fullmatch(file.name)
            or "docs" in folders and file.suffix.lower() in _TEXT and not _CONFIG_TEXT.search(file.name)):
        return "docs", ""
    return None, "it's neither documentation nor a file with the project's version"


def _allowed(path: str) -> tuple[Path, str]:
    """The file at `path` and what kind of edit it takes. Raises for one the coordinator may not change."""
    root = workspace()
    named = Path(os.path.normpath(root / os.path.expanduser(path)))
    file = named.resolve()
    kinds = allowed_kinds()
    # A link is judged by what it leads to, and by its own name: CLAUDE.md is often a link to another file
    kind, why = _named(file)
    if kind is not None and named != file and root in named.parents and _named(named)[0] is None:
        kind, why = _named(named)
    if kind is not None and file.exists() and file.name not in os.listdir(file.parent):
        kind, why = None, "its name is spelled differently on disk"
    if kind is not None and not _is_git():
        kind, why = None, "the workspace isn't a git repository"
    if kind is not None and git_ignores(file, root):
        kind, why = ("notes", "") if file.suffix.lower() == ".md" else (None, "git ignores it, and it isn't a Markdown note")
    if kind is not None and kind not in kinds:
        kind, why = None, f"COORDINATOR_EDITS doesn't allow changing {KINDS[kind]}"
    if kind is None:
        what = f"In the repository you may change only {_may(kinds)}" if kinds else "You change nothing in the repository"
        raise ValueError(f"{path} isn't yours to change: {why}. {what}. Give the change to a worker")
    return file, kind


def _text(file: Path, path: str) -> str | None:
    if not file.exists():
        return None
    if not file.is_file():
        raise ValueError(f"{path} isn't a file")
    try:
        return files._read_exact(file)
    except UnicodeDecodeError:
        raise ValueError(f"{path} isn't a text file") from None


def _lines_changed(before: str, after: str) -> tuple[int, str]:
    """How many lines an edit changes, and the text of those it puts in."""
    old, new = before.splitlines(keepends=True), after.splitlines(keepends=True)
    count, put = 0, ""
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag != "equal":
            count += max(i2 - i1, j2 - j1)
            put += "".join(new[j1:j2])
    return count, put


def _versions(name: str, text: str) -> tuple[dict[tuple[str, ...], str], object]:
    """The versions in a project file, and everything else in it."""
    data = json.loads(text) if name.endswith(".json") else tomllib.loads(text)
    found: dict[tuple[str, ...], str] = {}
    for keys in VERSIONS[name]:
        at = data
        for key in keys[:-1]:
            at = at.get(key) if isinstance(at, dict) else None
        if isinstance(at, dict) and isinstance(at.get(keys[-1]), str):
            found[keys] = at.pop(keys[-1])
    return found, data


def _only_the_version(name: str, before: str, after: str) -> bool:
    """Whether an edit of a project file changes its version and nothing else, comments and layout included."""
    try:
        (old, rest), (new, new_rest) = _versions(name, before), _versions(name, after)
    except ValueError:
        return False
    changed = {(old[keys], new.get(keys, "")) for keys in old if old[keys] != new.get(keys)}
    if not changed or old.keys() != new.keys() or rest != new_rest or not all(_VERSION.fullmatch(v) for _, v in changed):
        return False
    lines, new_lines = before.splitlines(keepends=True), after.splitlines(keepends=True)
    return len(lines) == len(new_lines) and all(
        a == b or any(a[:m.start()] + put + a[m.end():] == b for was, put in changed for m in re.finditer(re.escape(was), a))
        for a, b in zip(lines, new_lines, strict=True))


def _check_change(path: str, file: Path, kind: str, before: str | None, after: str) -> None:
    if before == after:
        raise ValueError(f"{path} has that text already: nothing would change")
    if kind == "version":
        if before is None or not _only_the_version(file.name, before, after):
            raise ValueError(f"in {path} you may change only the project's version, and this changes something else or no "
                             f"version. Nothing was changed. Give the change to a worker")
        return
    count, put = _lines_changed(before or "", after)
    if count > MAX_LINES:
        raise ValueError(f"this changes {count} lines of {path}, more than the {MAX_LINES} you may change in one edit. "
                         f"Nothing was changed. Give the change to a worker")
    if _secret_line(put) is not None:
        raise ValueError("the new text looks like it holds a secret, which would be committed. Nothing was changed")


def _pathspec(file: Path) -> str:
    # Not git's --literal-pathspecs, which the commit's hooks would inherit
    return f":(literal){file.relative_to(workspace()).as_posix()}"


def _head() -> str | None:
    code, out = _run(["git", "rev-parse", "-q", "--verify", "HEAD"], 10)
    return out.split()[0] if code == 0 and out.strip() else None


def _clean(file: Path) -> bool:
    """Whether git sees no uncommitted changes to a file. Only by what it lists: it warns of a folder that isn't there yet."""
    done = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all", "--", _pathspec(file)],
                          cwd=workspace(), capture_output=True, text=True, timeout=60)
    return done.returncode == 0 and not done.stdout.strip()


def _check_repository(path: str, file: Path) -> str:
    """The commit the edit goes on top of. Raises when the repository or the file isn't in a state to commit it."""
    names = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")
    code, out = _run(["git", "rev-parse", *(arg for name in names for arg in ("--git-path", name))], 10)
    if code != 0 or any((workspace() / line).exists() for line in out.splitlines()):
        raise ValueError("the checkout is in the middle of a merge, a rebase or the like. Nothing was changed: "
                         "that has to be finished first")
    head = _head()
    if head is None or _run(["git", "symbolic-ref", "-q", "HEAD"], 10)[0] != 0:
        raise ValueError("the checkout isn't on a branch with commits, so there's nothing to commit this to. "
                         "Nothing was changed")
    if not _clean(file):
        raise ValueError(f"{path} has uncommitted changes that aren't yours to commit. Nothing was changed: "
                         f"they have to be committed or put away first")
    # Another letter than H: git was told to overlook changes to the file, so its status doesn't show them
    if file.exists() and not _run(["git", "ls-files", "-v", "--", _pathspec(file)], 30)[1].startswith("H "):
        raise ValueError(f"git doesn't follow changes to {path}, so it can't be committed. Nothing was changed")
    return head


def _message(subject: str, diff: str) -> tuple[str, str]:
    """The commit's message, checked as the coding flow checks its own, and what was taken off it."""
    subject = subject.strip()
    if not subject:
        raise ValueError("an edit to the repository is committed at once: say what it changes in commit_subject. "
                         "Nothing was changed")
    if "\n" in subject:
        raise ValueError("commit_subject is one line. Nothing was changed")
    message, wrong = _usable_commit_message(subject, _commit_rules(workspace()), _recent_subjects(), diff=diff)
    if message is None:
        raise ValueError(f"commit_subject can't be used: {wrong}. Nothing was changed")
    return message, wrong


def _commit(file: Path, message: str, new: bool) -> tuple[int, str]:
    if new:
        code, out = _run(["git", "add", "--", _pathspec(file)], 60)
        if code != 0:
            return code, out
    identity: list[str] = []
    if _run(["git", "config", "user.name"], 10)[0] != 0:
        identity += ["-c", "user.name=modulus"]
    if _run(["git", "config", "user.email"], 10)[0] != 0:
        identity += ["-c", "user.email=modulus@localhost"]
    stop, deadline = _stop_flag(), time.monotonic() + COMMIT_TIMEOUT
    try:
        # --only: what the person has staged stays staged, and out of this commit
        done = _git_until_stopped(
            str(workspace()), *identity, "commit", "-q", *_coauthor_trailer_args(message), "-m", message, "--only",
            "--", _pathspec(file), stopped=lambda: time.monotonic() > deadline or stop is not None and stop())
    except Stopped:
        if stop is not None and stop():
            raise
        return 1, f"it took longer than {COMMIT_TIMEOUT} seconds"
    return done.returncode, done.stdout + done.stderr


def _names(*args: str) -> set[str]:
    """The files a `git diff` or `git diff-tree` names, from the top of the repository."""
    done = subprocess.run(["git", *args, "--name-only", "--no-renames", "-z"], cwd=workspace(), capture_output=True,
                          text=True, errors="surrogateescape", timeout=60)
    return {name for name in done.stdout.split("\0") if name} if done.returncode == 0 else set()


def _take_back_wider_commit(file_name: str, head: str) -> list[str]:
    """
    Undo the commit just made on `head` when a commit hook added other files to it (`git add -u`): they're the person's.
    Only the branch moves back: the hook's files went into the commit from an index of its own. Returns their names.
    """
    now = _head()
    if now is None or now == head or _run(["git", "rev-parse", f"{now}^@"], 10)[1].split() != [head]:
        return []
    others = sorted(_names("diff", head, now) - {file_name})
    # With what it was, so that a commit someone else made on top meanwhile isn't lost
    if others and _run(["git", "update-ref", "-m", "modulus: take back an edit's commit", "HEAD", head, now], 30)[0] != 0:
        raise ValueError(f"a commit hook added other files to the commit {now[:10]} ({', '.join(others[:5])}), and it couldn't "
                         f"be taken back: tell the person")
    return others


def _put_back(file: Path, original: bytes | None, wrote: bytes | None, folders: list[Path]) -> str:
    """
    The file as it was, in the index too: it had no changes there when the edit began. Returns what else to say: where
    the text is that someone or something else (the person, a commit hook) wrote in it since the edit, if any.
    """
    said = ""
    if wrote is not None and file.is_file() and file.read_bytes() not in (wrote, original):
        said = f" It had been changed since your edit: that version is kept in {rewind.back_up(file)}, tell the person."
    if original is None:
        file.unlink(missing_ok=True)
        _read.pop(file, None)
    else:
        file.write_bytes(original)
        _read[file] = file.stat().st_mtime_ns
    code, out = _run(["git", "reset", "-q", "--", _pathspec(file)], 30)
    if code != 0:
        said += f" It's still staged, because git couldn't take it out of the index: {out.strip()[-500:]}"
    for folder in folders:
        if folder.is_dir():
            rewind._remove_empty(folder)
    # So that /undo doesn't take it for a change someone else made since
    rewind.wrote(file)
    return said


def _edit_and_commit(path: str, file: Path, kind: str, subject: str, updated: Callable[[str | None], str],
                     write: Callable[[], str]) -> str:
    from modulus.core.git import merge_queue

    if merges := merge_queue.queued(str(workspace())):
        raise ValueError(f"a merge into this repository is queued or running ({', '.join(str(m.get('branch')) for m in merges)}). "
                         f"Nothing was changed: make the edit once its report has come")
    head = _check_repository(path, file)
    before = _text(file, path)
    after = updated(before)
    _check_change(path, file, kind, before, after)
    message, note = _message(subject, files._diff(path, before or "", after))
    original, wrote = file.read_bytes() if before is not None else None, None
    folders = [folder for folder in file.parents if not folder.exists()]
    prefix = _run(["git", "rev-parse", "--show-prefix"], 10)[1].strip()
    name = prefix + file.relative_to(workspace()).as_posix()
    try:
        said = write()
        wrote = file.read_bytes()
        _, out = _commit(file, message, new=original is None)
    except BaseException:
        if name not in _names("diff", head, "HEAD"):
            _put_back(file, original, wrote, folders)
        raise
    if others := _take_back_wider_commit(name, head):
        more = _put_back(file, original, wrote, folders)
        raise ValueError(f"a commit hook added other files to the commit ({', '.join(others[:5])}), so it was taken back, and "
                         f"{path} was put back as it was.{more} Give the change to a worker")
    # Not by git's exit code: a commit that was made ends in an error when its post-commit hook runs out of time
    if name not in _names("diff", head, "HEAD"):
        more = _put_back(file, original, wrote, folders)
        raise ValueError(f"the commit failed, so {path} was put back as it was.{more} Git said: {out.strip()[-2000:]}")
    # A commit hook may have written the file again
    if file.is_file():
        _read[file] = file.stat().st_mtime_ns
        rewind.wrote(file)
    commit = _run(["git", "rev-parse", "--short", "HEAD"], 10)[1].strip()
    more = f"Committed as {commit}: {message.splitlines()[0]}" + (f" ({note}, so it was taken off)" if note else "")
    if kind == "version":
        more += "\nNo tests were run: a version bump changes no code that ran in the last suite."
    return ToolOutput(f"{said}\n\n{more}", diff=getattr(said, "diff", None))


def make(path: str, subject: str, updated: Callable[[str | None], str], write: Callable[[], str]) -> str:
    """
    Make one edit to the repository. `updated` gives the file's new text from its text now (None: there's no file), to
    check it before anything is written, and `write` is the file tool's call that makes the edit.
    """
    file, kind = _allowed(path)
    if kind == "notes":
        backup = rewind.back_up(file)
        said = write()
        kept = f" The file as it was: {backup}" if backup else ""
        return ToolOutput(f"{said}\n\nGit ignores this file, so there is nothing to commit.{kept}",
                          diff=getattr(said, "diff", None))
    with ExitStack() as held:
        try:
            # Stopped from the start, so it only tries: a merge holds the lock for as long as its tests take
            held.enter_context(_git_merge_lock(str(workspace()), stopped=lambda: True))
        except Stopped:
            raise ValueError("a merge is running. Nothing was changed: make the edit once it has ended") from None
        return _edit_and_commit(path, file, kind, subject, updated, write)
