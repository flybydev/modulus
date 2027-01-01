# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Whose a file is while several workers of a coordinator change one repository: the `files` of a worker's brief
(modulus/core/sessions/brief.py) are its own for as long as its session's registry entry names them, which is while it's at work.

Another worker is asked about before it edits one with the file tools (`permit_edit`). What gets past them, such as a shell
command, is told in the request's outcome (`note_outside`). Being a worker's own allows nothing: every other check stays.
"""

from __future__ import annotations

import subprocess
import sys
import unicodedata
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from code_tools.approvals.actions import Action
from code_tools.approvals.paths import first_lines
from code_tools.approvals.permissions import permit
from code_tools.state import checkout_of, git_ignores, workspace
from modulus.core.git.run import git
from modulus.core.sessions.brief import current_brief

# How many files a note names
NAMED = 3


def _same(path: str) -> str:
    """A path as macOS and Windows compare it: in any letter case."""
    return unicodedata.normalize("NFC", path).casefold()


def matcher(names: Iterable[str], top: Path) -> Callable[[str], bool]:
    """
    Whether a path, relative to the repository's top folder, is one of a brief's `files`: a path, a folder with all that's
    in it, or a glob. All of them start at the top, also `*.py`, which is the ones there. A link names its target too, as
    that's the file an edit through it changes.
    """
    from code_tools.editing.files import glob_regex  # it imports this module

    names = list(names)
    targets = [(top / name).resolve() for name in names if (top / name).exists()]
    names = [_same(name) for name in (*names, *(t.relative_to(top).as_posix() for t in targets if top in t.parents))]
    globs = [glob_regex(f"./{name}") for name in names]

    def matches(path: str) -> bool:
        path = _same(path)
        return any(path == name or path.startswith(f"{name}/") for name in names) or any(g.fullmatch(path) for g in globs)
    return matches


def _files_of(entry: dict[str, Any]) -> list[str]:
    """The files a session's registry entry says are its own now."""
    return [str(name) for task in entry.get("tasks") or [] if isinstance(task, dict) for name in task.get("files") or []]


def _owners(repository: Path, coordinator: str) -> dict[str, dict[str, Any]]:
    """The live workers of a coordinator that have files of their own in a repository, by address."""
    from modulus.core.sessions.bus import workers_of

    found = {}
    for entry in workers_of(coordinator):
        theirs = checkout_of(Path(str(entry.get("folder") or "/")).resolve()) if _files_of(entry) else None
        if theirs is not None and theirs[1] == repository:
            found[str(entry["session_id"])] = entry
    return found


def _named(entry: dict[str, Any]) -> str:
    name = entry.get("name")
    return str(entry["session_id"]) + (f" ({name})" if name else "")


def _coordinator_and_me() -> tuple[str, str]:
    from modulus.core.sessions.bus import coordinator_of, current_session_context

    coordinator = coordinator_of()
    return coordinator.session_id if coordinator is not None else "", str(
        (current_session_context() or {}).get("session_id") or "")


def permit_edit(file: Path, change: Callable[[], str]) -> str | None:
    """
    None when this worker may change a file as far as other workers go, else why not. Another worker's is asked about, in
    every approval mode. One of its own never is, also when another has it too: that's how two share a file. `change` is
    what whoever decides is shown.
    """
    coordinator, me = _coordinator_and_me()
    here = checkout_of(file.parent) if coordinator else None
    if here is None:
        return None
    top, repository = here
    path = file.relative_to(top).as_posix()
    workers = _owners(repository, coordinator)
    work, own = current_brief(), workers.pop(me, None)
    if matcher([*(work.brief.files if work is not None else ()), *(_files_of(own) if own is not None else ())], top)(path):
        return None
    theirs = {address: entry for address, entry in workers.items() if matcher(_files_of(entry), top)(path)}
    if not theirs or git_ignores(file, top):
        return None
    whose = " and ".join(f"worker {_named(entry)}" for entry in theirs.values())
    shown = change()
    return permit(Action(
        "write", f"{path} belongs to {whose}, which {'is' if len(theirs) == 1 else 'are'} at work. Edit it all the same?\n\n"
                 f"{first_lines(shown)}",
        # No `path`: a rule or mode that lets the agent write in a folder says nothing about whose the file is
        summary=f"edit {path}, which belongs to {whose}", change=shown,
        keys=tuple(f"file: {path} of {address}" for address in theirs), covers=f"`{path}` while it belongs to {whose}",
        lasting=False, person_decides=True, doing=f"edit {path}, which belongs to {whose}",
        needs=f"{path} belongs to {whose}, so editing it needs an approval, and no one can give it here"))


def overlaps(names: list[str], target: dict[str, Any], coordinator: str) -> str:
    """What to tell a coordinator that gives the worker `target` these files: which of them another worker has now."""
    here = checkout_of(Path(str(target.get("folder") or "/")).resolve())
    if here is None:
        return ". `files` does nothing there: its folder isn't in a git repository"
    top, repository = here
    workers = _owners(repository, coordinator)
    workers.pop(str(target.get("session_id")), None)
    if not workers:
        return ""
    known, ours, said = _known_files(top), matcher(names, top), []
    for entry in workers.values():
        theirs = _files_of(entry)
        has = matcher(theirs, top)
        # The names too: a file may not be there yet, and a glob matches itself
        if both := sorted({path for path in (*known, *names, *theirs) if ours(path) and has(path)}):
            more = f" and {len(both) - NAMED} more" if len(both) > NAMED else ""
            said.append(f". These files are worker {_named(entry)}'s too, and neither is asked before it edits them: "
                        f"{', '.join(both[:NAMED])}{more}")
    return "".join(said)


def _known_files(top: Path) -> list[str]:
    try:
        out = git(top, "ls-files", "-z", "--cached", "--others", "--exclude-standard", timeout=30, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return []
    return [name for name in out.stdout.split("\0") if name] if out.returncode == 0 else []


def note_outside(files: Iterable[str]) -> None:
    """
    Keep for the outcome which files of a change aren't the brief's, with whose they are: those first. A brief without files
    has only another worker's there.
    """
    work = current_brief()
    if work is None:
        return
    try:
        work.outside = _outside(work.brief.files, files)
    except Exception as exc:
        # What became of the work is told all the same
        print(f"[modulus] warning: which files are outside the brief couldn't be worked out: {exc}", file=sys.stderr)


def _outside(names: tuple[str, ...], files: Iterable[str]) -> list[dict[str, str]]:
    coordinator, me = _coordinator_and_me()
    here = checkout_of(workspace()) if coordinator else None
    top = here[0] if here is not None else workspace()
    workers = _owners(here[1], coordinator) if here is not None else {}
    workers.pop(me, None)
    owned = {address: matcher(_files_of(entry), top) for address, entry in workers.items()}
    own, found = matcher(names, top), []
    for path in sorted(files):
        owner = next((address for address, has in owned.items() if has(path)), "")
        if not own(path) and (owner or names):
            found.append({"path": path, **({"owner": owner} if owner else {})})
    return sorted(found, key=lambda one: "owner" not in one)
