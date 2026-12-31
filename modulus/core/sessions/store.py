# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Session persistence and lookup helpers for `modulus run`."""

import contextlib
import json
import os
import secrets
import sys
from collections.abc import Iterator
from datetime import UTC
from pathlib import Path

# The last conversation of each deployment in each folder, for --continue
_DEFAULT_SESSIONS = Path(".modulus") / "sessions"
SESSIONS = _DEFAULT_SESSIONS
# The earlier conversations at an address that are kept with the last one
MAX_WAS = 20
# The conversations of a folder that are kept, and how many more keep only their address: who writes to one still goes by it
MAX_SESSIONS, MAX_ADDRESSES = 20, 200


def _sessions_dir() -> Path:
    run_mod = sys.modules.get("modulus.cli.commands.run")
    if run_mod is not None:
        run_sessions = getattr(run_mod, "SESSIONS", _DEFAULT_SESSIONS)
        if run_sessions != _DEFAULT_SESSIONS:
            return run_sessions
    return SESSIONS


@contextlib.contextmanager
def _changing(deployment: str) -> Iterator[None]:
    """Held from reading the saved sessions to writing them, so that two chats don't undo each other's change."""
    from modulus.core.process import hold_file

    try:
        held = hold_file(_sessions_dir() / f"{deployment}.lock")
    except OSError:
        # A home folder that can't be locked, say
        yield
        return
    with held:
        yield


def _load_sessions(deployment: str) -> dict:
    path = _sessions_dir() / f"{deployment}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _normalize_entries(raw) -> list:
    if isinstance(raw, str):
        return [{"id": raw, "updated": ""}]
    if isinstance(raw, list):
        return [e if isinstance(e, dict) else {"id": str(e), "updated": ""} for e in raw if e]
    return []


def list_sessions(deployment: str, workspace: str) -> list:
    """Recent sessions for `deployment` in `workspace`, newest first."""
    return _normalize_entries(_load_sessions(deployment).get(workspace))


def every_session() -> list[dict]:
    """What's saved of the conversations of every deployment and folder."""
    return [entry for file in sorted(_sessions_dir().glob("*.json"))
            for saved in _load_sessions(file.stem).values() for entry in _normalize_entries(saved)]


def record_session(
    deployment: str,
    workspace: str,
    session_id: str,
    snippet: str | None = None,
    tasks: list[dict] | None = None,
    reports_to: str | None = None,
    address: str | None = None,
    chat_name: str | None = None,
    left_at: list[str] | None = None,
) -> None:
    """Remember `session_id` as the most recent session for `deployment` in `workspace`. What isn't given (the name,
    the tasks, the session it reports to) stays as it was saved; `reports_to` "" takes that link off.

    `address` is that of the chat the conversation is held in (addresses.py). It's this conversation's from now on, and
    no longer that of the ones that had it before, which `was` lists. `chat_name` is that chat's name (--name).
    `left_at` has the addresses with messages for it that couldn't be moved to its own yet: they go with the address."""
    with _changing(deployment):
        sessions = _load_sessions(deployment)
        sessions[workspace] = _recorded(_normalize_entries(sessions.get(workspace)), session_id, snippet, tasks, reports_to,
                                        address, chat_name, left_at)
        _save_sessions(deployment, sessions)


def _recorded(entries: list, session_id: str, snippet: str | None, tasks: list[dict] | None, reports_to: str | None,
              address: str | None, chat_name: str | None, left_at: list[str] | None = None) -> list:
    """A folder's entries with `session_id` as the most recent one (record_session)."""
    from datetime import datetime
    existing = next((e for e in entries if e.get("id") == session_id), None)
    clean_snippet = " ".join(snippet.split())[:60] if snippet else ""
    saved_snippet = (existing.get("snippet") if existing else "") or clean_snippet
    entry: dict = {"id": session_id, "updated": datetime.now(UTC).strftime("%Y-%m-%d %H:%M")}
    if saved_snippet:
        entry["snippet"] = saved_snippet
    if existing and existing.get("name"):
        entry["name"] = existing["name"]
    saved_tasks = tasks if tasks is not None else (existing.get("tasks") if existing else None)
    if saved_tasks:
        entry["tasks"] = saved_tasks
    link = reports_to if reports_to is not None else (existing.get("reports_to") if existing else None)
    if link:
        entry["reports_to"] = link
    for key, given in (("address", address), ("chat_name", chat_name)):
        if (kept := given if given is not None else (existing or {}).get(key)) is not None:
            entry[key] = kept
    if left := left_at if left_at is not None else (existing or {}).get("left_at"):
        entry["left_at"] = left
    was = list((existing or {}).get("was") or [])
    if address:
        for other in entries:
            if other.get("id") != session_id and address_of(other) == address:
                was = [other["id"], *(other.pop("was", None) or []), *was]
                # Not taken out: without one, its own id would be its address
                other["address"] = ""
                if left_at is not None:
                    other.pop("left_at", None)
    if was := [one for one in dict.fromkeys(was) if one != session_id][:MAX_WAS]:
        entry["was"] = was
    entries = [entry] + [e for e in entries if e.get("id") != session_id]
    held = {address_of(e) for e in entries}
    # One without an address says so only while its id is another's: else the many that /new leaves would push out addresses
    older = [{k: e[k] for k in ("id", "updated", "address", "chat_name", "reports_to", "left_at") if k in e}
             for e in entries[MAX_SESSIONS:]
             if e.get("left_at") or address_of(e) != e.get("id") and (address_of(e) or e.get("id") in held)]
    return (entries[:MAX_SESSIONS] + older)[:MAX_ADDRESSES]


def address_of(entry: dict) -> str:
    """The address a saved conversation is reached by, or "" when that went on to a later one."""
    return str(entry.get("address", entry.get("id")) or "")


def saved_session(deployment: str, workspace: str, session_id: str) -> dict:
    """What's saved of a conversation, or {}."""
    return next((e for e in list_sessions(deployment, workspace) if e.get("id") == session_id), {})


def session_tasks(deployment: str, workspace: str, session_id: str) -> list[dict]:
    """Return the saved task list for `session_id`, or [] for older entries without one."""
    entries = list_sessions(deployment, workspace)
    entry = next((e for e in entries if e.get("id") == session_id), None)
    if not entry:
        return []
    raw = entry.get("tasks")
    if not isinstance(raw, list):
        return []
    return [t for t in raw if isinstance(t, dict) and "id" in t]


def session_reports_to(deployment: str, workspace: str, session_id: str) -> str | None:
    """The id of the session `session_id` was saved as reporting to (its coordinator), or None."""
    entry = next((e for e in list_sessions(deployment, workspace) if e.get("id") == session_id), None)
    return str(entry.get("reports_to") or "") or None if entry else None


def session_label(entry: dict) -> str:
    """What to show for a session: the name it was given, else the start of its first message."""
    return entry.get("name") or entry.get("snippet") or ""


def find_session(entries: list, wanted: str) -> dict | None:
    """A session by its number in `entries`, or by its id, its address, its chat's name, or the start of its id."""
    if wanted.isdigit() and 1 <= int(wanted) <= len(entries) and len(wanted) < 4:
        return entries[int(wanted) - 1]
    ways = (lambda e: e["id"] == wanted, lambda e: address_of(e) == wanted, lambda e: e.get("chat_name") == wanted,
            lambda e: e["id"].startswith(wanted), lambda e: address_of(e).startswith(wanted))
    return next((e for way in ways if wanted for e in entries if way(e)), None)


def _save_sessions(deployment: str, sessions: dict) -> None:
    path = _sessions_dir() / f"{deployment}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    # In one go: who reads it meanwhile gets the whole file, the old or the new one
    new = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        new.write_text(json.dumps(sessions, indent=1), encoding="utf-8")
        os.replace(new, path)
    finally:
        new.unlink(missing_ok=True)


def rename_session(deployment: str, workspace: str, session_id: str, name: str) -> bool:
    """Give a session a name (an empty one takes the name off). False when the session isn't remembered."""
    with _changing(deployment):
        sessions = _load_sessions(deployment)
        entries = _normalize_entries(sessions.get(workspace))
        entry = next((e for e in entries if e.get("id") == session_id), None)
        if entry is None:
            return False
        name = " ".join(name.split())[:60]
        if name:
            entry["name"] = name
        else:
            entry.pop("name", None)
        sessions[workspace] = entries
        _save_sessions(deployment, sessions)
    return True


def delete_session(deployment: str, workspace: str, session_id: str, in_use: str = "") -> bool:
    """Forget a session in the list (its conversation memory is the caller's to clear). False when it isn't there.
    `in_use` is the address of the chat that asks: what was sent there stays."""
    with _changing(deployment):
        sessions = _load_sessions(deployment)
        entries = _normalize_entries(sessions.get(workspace))
        kept = [e for e in entries if e.get("id") != session_id]
        if len(kept) == len(entries):
            return False
        sessions[workspace] = kept
        _save_sessions(deployment, sessions)
    from modulus.core.sessions import messages
    from modulus.core.sessions.addresses import claim, claim_unlocked

    # They're kept by address, which a running chat may have, or a later conversation
    deleted = next(e for e in entries if e.get("id") == session_id)
    if address_of(deleted) == in_use:
        return True
    others = {address_of(e) for e in kept}
    left = [one for one in deleted.get("left_at") or [] if one not in others]
    for address in [one for one in (address_of(deleted), *left) if one]:
        try:
            held = claim(address)
        except OSError:
            held = claim_unlocked(address)
        if held is not None:
            try:
                messages.forget(address)
            finally:
                held.release()
    return True


def session_for(deployment: str, workspace: str, carry_on: bool) -> str:
    """This folder's last conversation with the deployment (to carry on), or a new one, remembered as its last."""
    entries = list_sessions(deployment, workspace)
    session = entries[0]["id"] if (carry_on and entries) else None
    if session is None:
        from modulus.core.sessions.addresses import new_address

        session = secrets.token_hex(6)
        record_session(deployment, workspace, session, address=new_address())
    return session
