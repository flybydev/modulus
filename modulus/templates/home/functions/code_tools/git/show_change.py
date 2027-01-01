# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
What a worker changed, for the coordinator that checks it: `show_change`, by branch, session or commit. Only the change
itself: not the person's own files the worktree started from (its snapshot), nor what the origin branch brought when it
was merged in. The files first, then a file or a part of one at a time, so that nothing is cut in the middle.

A branch is gone once its change has landed. The run's record (modulus/core/runs.py) has the commit it landed as, and
the origin branch's reflog where that change begins. It also has the session that made the change, by its address and
its conversation (modulus/core/sessions/addresses.py), so one that has closed is found too.

Nothing in a checkout changes: at most git gets a few objects that nothing points to.
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from code_tools.approvals.secret_names import SENSITIVE
from code_tools.state import workspace
from modulus.core.git.branches import is_ancestor, merge_trees, work_start
from modulus.core.git.run import git
from modulus.core.git.worktree import list_worktrees, snapshot_at_start, snapshot_working_tree, uncommitted_files
from modulus.core.resources.tool import function
from modulus.core.runs import RUNS_DIR

# A part of a diff, in characters. A single line that's longer is a part of its own, whole
PART_CHARS = 12_000
# How many of the newest runs are looked through for a session's change or a branch that's gone
RECORDS = 400
ALL = "all"


@dataclass(frozen=True)
class _Change:
    # What it's called, and how it stands
    name: str
    state: str
    # The change is all that differs from the one commit (or tree) to the other
    start: str
    tip: str


@dataclass(frozen=True)
class _File:
    path: str
    # Its earlier name, when it was renamed
    old: str
    kind: str
    counts: str

    @property
    def secret(self) -> bool:
        return any(SENSITIVE.search(f"/{path}") for path in (self.path, self.old) if path)


def _out(root: Path, *args: str) -> str:
    done = git(root, *args)
    if done.returncode != 0:
        raise ValueError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout


def _commit(root: Path, name: str) -> str:
    """The commit `name` stands for, "" when there's none here."""
    return git(root, "rev-parse", "-q", "--verify", "--end-of-options", f"{name}^{{commit}}").stdout.strip()


# ---------- the runs' records ----------

def _merge_steps(trace: Any) -> Iterator[dict[str, Any]]:
    """What the merge steps of a run said, as data, oldest first."""
    for entry in trace if isinstance(trace, list) else []:
        yield from _merge_steps(entry.get("steps") or entry.get("trace"))
        if str(entry.get("step") or "").startswith("merge"):
            try:
                said = json.loads(entry.get("output") or "")
            except (TypeError, ValueError):
                continue
            if isinstance(said, dict) and isinstance(said.get("merge"), dict):
                yield said


def _work_of(record: dict[str, Any]) -> tuple[str, str]:
    """The branch a run made its change on, and the commit it landed as: "" for what isn't known."""
    info, branch, landed = record.get("worktree"), "", str(record.get("merged_commit") or "")
    if isinstance(info, dict) and info.get("branch"):
        return str(info["branch"]), landed
    for said in _merge_steps(record.get("trace")):
        facts = said["merge"]
        if facts.get("merged"):
            # `branch` is where it landed: only the answer names the one it was on
            named = re.search(r"\bMerged (\S+) into ", str(said.get("answer") or ""))
            branch, landed = named.group(1) if named else "", landed or str(facts.get("commit") or "")
        else:
            branch = str(facts.get("branch") or "")
    return branch, landed


def _records(having: str) -> Iterator[dict[str, Any]]:
    """The newest runs whose record has a match of the pattern `having`, the newest first."""
    def changed(file: Path) -> float:
        try:
            return file.stat().st_mtime
        except OSError:
            return 0.0
    for file in sorted(RUNS_DIR.glob("*/*.json"), key=changed, reverse=True)[:RECORDS]:
        try:
            text = file.read_text(encoding="utf-8")
            record = json.loads(text) if re.search(having, text) else None
        except (OSError, ValueError):
            continue
        if isinstance(record, dict):
            yield record


# ---------- which change is meant ----------

def _origin(root: Path) -> str:
    """The branch that workers' changes land on: the one checked out here, or where this worktree's own work goes."""
    from modulus.core.resources.agent import ORIGIN_BRANCH

    return ORIGIN_BRANCH.get() or git(root, "branch", "--show-current").stdout.strip() or "HEAD"


def _landed(root: Path, commit: str, name: str) -> _Change:
    """A change that is on the origin branch, `commit` being its last commit."""
    origin = _origin(root)
    # Where the branch was before it: a change can be several commits
    log = git(root, "reflog", "show", "--format=%H", origin, "--").stdout.split()
    before = log[log.index(commit) + 1] if commit in log[:-1] else ""
    if not before or not is_ancestor(root, before, commit):
        before = _commit(root, f"{commit}^")
    if not before:
        raise ValueError(f"{commit[:10]} has no commit before it to compare with")
    return _Change(name, f"merged into {origin} as {commit[:10]}", before, commit)


def _on_branch(root: Path, branch: str, landed: str = "") -> _Change:
    """A change on a branch that's still here, with what isn't committed yet in its worktree."""
    origin = _origin(root)
    start = work_start(root, origin, snapshot_at_start(str(root), branch), branch)
    folder = next((tree["worktree"] for tree in list_worktrees(str(root))
                   if tree.get("branch") == branch and Path(tree["worktree"]).is_dir()), None)
    open_files = uncommitted_files(folder) if folder else []
    if folder and open_files:
        return _Change(branch, f"not merged into {origin}; {len(open_files)} of its files aren't committed yet", start,
                       snapshot_working_tree(folder))
    if landed and not git(root, "diff", "--quiet", start, branch).returncode:
        return _landed(root, landed, branch)
    return _Change(branch, f"committed on its branch, not merged into {origin}", start, _commit(root, branch))


def _of_record(root: Path, record: dict[str, Any], title: str = "") -> _Change | None:
    branch, landed = _work_of(record)
    name = f"{branch or landed[:10]}{title}"
    if branch and _commit(root, f"refs/heads/{branch}"):
        found = _on_branch(root, branch, landed)
        return _Change(name, found.state, found.start, found.tip)
    return _landed(root, landed, name) if landed and _commit(root, landed) else None


def _known_sessions() -> list[dict[str, Any]]:
    """The sessions that are open or saved: their address, name, and the conversations held there, the present one first."""
    from modulus.core.sessions.bus import list_live_sessions
    from modulus.core.sessions.store import address_of, every_session

    known = [{"session_id": str(entry.get("session_id") or ""), "name": str(entry.get("name") or ""), "live": True,
              "held": [str(entry.get("conversation") or entry.get("session_id") or ""), *(entry.get("was") or [])]}
             for entry in list_live_sessions()]
    by_address = {one["session_id"]: one for one in known}
    for entry in every_session():
        address, held = address_of(entry), [str(entry.get("id") or ""), *(entry.get("was") or [])]
        if address in by_address:
            by_address[address]["held"] += held
        elif address:
            by_address[address] = {"session_id": address, "name": str(entry.get("chat_name") or ""), "live": False, "held": held}
    return list(by_address.values())


def _conversation(record: dict[str, Any]) -> str:
    """The conversation of a run's session: a task beside the first has the same id with its number."""
    return re.sub(r"-p\d+$", "", str(record.get("session_id") or ""))


def _several(wanted: str, ids: list[str]) -> ValueError:
    return ValueError(f"{wanted!r} can be several sessions: {', '.join(sorted(ids))}. Give the whole ID")


def _of_session(root: Path, wanted: str) -> tuple[_Change | None, str]:
    """
    The last change of the session that `wanted` names, by its address, its name, a conversation, or the start of an ID,
    and which session that is ("" for none). A conversation stands for the changes made in it, an address or a name for all
    that this session made. ValueError when it can be several.
    """
    from modulus.core.sessions.addresses import match

    known = _known_sessions()
    named = match(({key: one[key] for key in ("session_id", "name")} for one in known), wanted)
    named = [one for one in known if one["session_id"] in {entry["session_id"] for entry in named}]
    # An open session has its name now, whoever had it before
    whole = [one for one in named if wanted in (one["session_id"], one["name"])]
    whole = [one for one in whole if one["live"]] or whole
    if len(whole) > 1:
        raise _several(wanted, [one["session_id"] for one in whole])
    if whole:
        address = whole[0]["session_id"]
    elif len(wanted) < 4:
        return None, ""
    else:
        # Also the ones of which only their runs are left
        ids = {one["session_id"] for one in named}
        for record in _records(rf'"(?:session_id|address)":\s*"{re.escape(wanted)}'):
            ids |= {one for one in (str(record.get("address") or ""), _conversation(record)) if one.startswith(wanted)}
        if wanted in ids:
            ids = {wanted}
        if len(ids) > 1:
            raise _several(wanted, list(ids))
        if not ids:
            return None, ""
        address = ids.pop()
    entry = next((one for one in known if one["session_id"] == address), None)
    held = list(dict.fromkeys(entry["held"])) if entry is not None else [address]
    among = "|".join(re.escape(one) for one in held)
    for record in _records(rf'"address":\s*"{re.escape(address)}"|"session_id":\s*"(?:{among})(?:-p\d+)?"'):
        conversation, made_at = _conversation(record), record.get("address")
        in_it = entry is None and conversation == address      # it's a conversation that was asked for
        # An older run doesn't say at which address it was made: then its conversation has to do
        if not in_it and (made_at != address if made_at else conversation not in held):
            continue
        if in_it:
            title = f" (session {record['session_id']})"
        else:
            title = f" (session {address}"
            if held != [conversation]:
                title += f", conversation {conversation}"
            if entry is not None and conversation in held[1:]:
                title += f", not the one it has now, {held[0]}"
            title += ")"
        # A request that changed nothing gives none
        found = _of_record(root, record, title)
        if found is not None:
            return found, address
    return None, address


def _find(root: Path, wanted: str) -> _Change:
    """The change of a branch (also by the end of its name), a session (its last one) or a commit."""
    wanted = wanted.strip()
    if not re.fullmatch(r"[\w./-]+", wanted) or wanted.startswith("-"):
        raise ValueError(f"{wanted!r} isn't a branch, a session or a commit")
    branches = _out(root, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()
    ending = [name for name in branches if name.endswith(f"-{wanted}")]
    if wanted in branches or len(ending) == 1:
        branch = wanted if wanted in branches else ending[0]
        landed = next((commit for one in _records(re.escape(branch)) for name, commit in [_work_of(one)] if name == branch), "")
        return _on_branch(root, branch, landed if _commit(root, landed) else "")
    found, session = _of_session(root, wanted)
    if found is not None:
        return found
    for record in _records(re.escape(wanted)):
        branch = _work_of(record)[0]
        if branch and (branch == wanted or branch.endswith(f"-{wanted}")):
            found = _of_record(root, record)
            if found is not None:
                return found
    commit = _commit(root, wanted)
    if not commit:
        raise ValueError(f"there's no change of {wanted!r} in {root}: no such branch or commit, and " + (
            f"session {session} changed nothing here in the last {RECORDS} runs" if session else "no such session"))
    for record in _records(commit):
        # The commit a change landed as is only its last one
        if _work_of(record)[1] == commit:
            return _landed(root, commit, _work_of(record)[0] or commit[:10])
    before = _commit(root, f"{commit}^")
    if not before:
        raise ValueError(f"{commit[:10]} has no commit before it to compare with")
    return _Change(commit[:10], f"only this one commit (none of the last {RECORDS} runs landed as it, so a change of several "
                                "commits isn't all here)", before, commit)


def _since(root: Path, change: _Change, seen: _Change) -> tuple[_Change, list[str]]:
    """What `change` has beyond the version `seen`, whatever each started from, and the files where that isn't exact."""
    put = merge_trees(root, change.start, seen.tip, base=seen.start)
    if put is None:
        raise ValueError("git couldn't put the one change where the other starts: comparing needs git 2.40 or later")
    return _Change(f"{change.name}, compared with {seen.name}", change.state, put.tree, change.tip), put.conflicts


# ---------- showing it ----------

def _clean(text: str) -> str:
    """Text for a model: what isn't UTF-8 in a file or a name comes from git as surrogates, which can't be sent or saved."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "-M")


def _files(root: Path, change: _Change) -> list[_File]:
    counts = _out(root, *_DIFF, "--numstat", "-z", change.start, change.tip, "--").split("\0")
    kinds = _out(root, *_DIFF, "--name-status", "-z", change.start, change.tip, "--").split("\0")
    found = []
    while len(kinds) > 1:
        kind, path, old = kinds.pop(0), kinds.pop(0), ""
        if kind[0] in "RC":
            old, path = path, kinds.pop(0)
        added, removed, named = counts.pop(0).split("\t", 2)
        if not named:
            del counts[:2]      # both names of a renamed file
        found.append(_File(path, old, {"A": "new", "D": "deleted", "R": "renamed"}.get(kind[0], ""),
                           "binary" if added == "-" else f"+{added} -{removed}"))
    return found


def _diff(root: Path, change: _Change, files: list[_File]) -> str:
    paths = [path for one in files for path in (one.old, one.path) if path]
    return _out(root, "--literal-pathspecs", *_DIFF, change.start, change.tip, "--", *paths) if paths else ""


def _parts(diff: str, size: int = PART_CHARS) -> list[str]:
    """A diff in parts of up to `size` characters: whole hunks where they fit, else whole lines."""
    parts, part = [], ""
    for hunk in re.split(r"^(?=@@ |diff --git )", diff, flags=re.MULTILINE):
        for piece in [hunk] if len(hunk) <= size else re.findall(r".*\n|.+", hunk):
            if part and len(part) + len(piece) > size:
                parts.append(part)
                part = ""
            part += piece
    return [*parts, part] if part else parts


def _listed(root: Path, change: _Change, files: list[_File]) -> str:
    lines = []
    for one in files:
        parts = 0 if one.secret else len(_parts(_diff(root, change, [one])))
        notes = [note for note in (one.kind + (f" from {one.old}" if one.old else ""), one.counts,
                                   "may hold secrets, not shown" if one.secret else f"{parts} parts" if parts > 1 else "") if note]
        lines.append(f"- {one.path} ({', '.join(notes)})")
    return "\n".join(lines)


@function("Show what a worker changed, to check it without running git yourself: by its branch, its session (its last change), "
          "or a commit, also after it was merged. Only the change itself, not the files its worktree started from nor "
          "what the main branch brought in. Without `file` it lists the changed files; then read one at a time, or all of a small "
          "change with file=\"all\". A long diff comes in parts, never cut in the middle. When a change you've checked was done "
          "again on another branch, `compare_with` the earlier one shows only what is different now. Read-only.", read_only=True)
def show_change(change: Annotated[str, "A branch (modulus/coding-1a2b3c4d, or only 1a2b3c4d), a session's address, name or conversation, or the first characters of its ID, or a commit"],
                file: Annotated[str, "One file of the list, or \"all\" for every file's diff (empty: only the list)"] = "",
                part: Annotated[int, "Which part, when it has several (the first is 1)"] = 1,
                compare_with: Annotated[str, "An earlier version of the same change, that you've checked: named like `change`"] = "") -> str:
    try:
        return _clean(_show(workspace(), change, file, part, compare_with))
    except ValueError as exc:
        raise ValueError(_clean(str(exc))) from None


def _show(root: Path, change: str, file: str, part: int, compare_with: str) -> str:
    shown, unsure = _find(root, change), []
    if compare_with:
        shown, unsure = _since(root, shown, _find(root, compare_with))
    files = _files(root, shown)
    head = f"{shown.name}: {shown.state}."
    if not files:
        return f"{head}\n{'Both versions make the same change' if compare_with else 'It changes no files'}."
    if unsure:
        head += (f"\nThe earlier version doesn't fit where this one starts in {', '.join(unsure)}: the diff there has git's conflict "
                 "markers on its removed lines, and how that was settled on the added ones.")
    if not file:
        whole = len(_parts(_diff(root, shown, [one for one in files if not one.secret])))
        return (f"{head}\n{len(files)} file{'' if len(files) == 1 else 's'} changed:\n{_listed(root, shown, files)}\n\n"
                f"All of it (file=\"{ALL}\") is {whole} part{'' if whole == 1 else 's'}.")
    wanted = [one for one in files if file in (one.path, one.old, _clean(one.path))] or (
        [one for one in files if not one.secret] if file == ALL else [])
    if not wanted:
        raise ValueError(f"it doesn't change {file}. It changes:\n" + "\n".join(f"- {one.path}" for one in files))
    if any(one.secret for one in wanted):
        raise ValueError(f"{file} may hold secrets, so its diff isn't shown")
    parts = _parts(_diff(root, shown, wanted))
    if not 1 <= part <= len(parts):
        raise ValueError(f"there's no part {part}: it has {len(parts)}")
    more = f"\n[part {part} of {len(parts)}: go on with part={part + 1}]" if part < len(parts) else ""
    return f"{head}\n{file}{f', part {part} of {len(parts)}' if len(parts) > 1 else ''}:\n\n{parts[part - 1]}{more}"
