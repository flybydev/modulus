# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Session persistence and lookup helpers for `modulus run`."""

import json
import secrets
import sys
from pathlib import Path
from typing import Optional

# The last conversation of each deployment in each folder, for --continue
SESSIONS = Path(".modulus") / "sessions"


def _sessions_dir() -> Path:
    run_mod = sys.modules.get("modulus.cli.commands.run")
    if run_mod is not None:
        run_sessions = getattr(run_mod, "SESSIONS", SESSIONS)
        if run_sessions != SESSIONS:
            return run_sessions
    return SESSIONS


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


def record_session(deployment: str, workspace: str, session_id: str, snippet: Optional[str] = None) -> None:
    """Remember `session_id` as the most recent session for `deployment` in `workspace`."""
    from datetime import datetime, timezone
    path = _sessions_dir() / f"{deployment}.json"
    sessions = _load_sessions(deployment)
    entries = _normalize_entries(sessions.get(workspace))
    existing = next((e for e in entries if e.get("id") == session_id), None)
    clean_snippet = " ".join(snippet.split())[:60] if snippet else ""
    saved_snippet = (existing.get("snippet") if existing else "") or clean_snippet
    entry = {"id": session_id, "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")}
    if saved_snippet:
        entry["snippet"] = saved_snippet
    if existing and existing.get("name"):
        entry["name"] = existing["name"]
    entries = [entry] + [e for e in entries if e.get("id") != session_id]
    sessions[workspace] = entries[:20]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sessions, indent=1), encoding="utf-8")


def session_label(entry: dict) -> str:
    """What to show for a session: the name it was given, else the start of its first message."""
    return entry.get("name") or entry.get("snippet") or ""


def find_session(entries: list, wanted: str) -> Optional[dict]:
    """A session by its number in `entries`, or by its id or the start of it."""
    if wanted.isdigit() and 1 <= int(wanted) <= len(entries) and len(wanted) < 4:
        return entries[int(wanted) - 1]
    return next((e for e in entries if e["id"].startswith(wanted)), None)


def _save_sessions(deployment: str, sessions: dict) -> None:
    path = _sessions_dir() / f"{deployment}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sessions, indent=1), encoding="utf-8")


def rename_session(deployment: str, workspace: str, session_id: str, name: str) -> bool:
    """Give a session a name (an empty one takes the name off). False when the session isn't remembered."""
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


def delete_session(deployment: str, workspace: str, session_id: str) -> bool:
    """Forget a session in the list (its conversation memory is the caller's to clear). False when it isn't there."""
    sessions = _load_sessions(deployment)
    entries = _normalize_entries(sessions.get(workspace))
    kept = [e for e in entries if e.get("id") != session_id]
    if len(kept) == len(entries):
        return False
    sessions[workspace] = kept
    _save_sessions(deployment, sessions)
    return True


def session_for(deployment: str, workspace: str, carry_on: bool) -> str:
    """This folder's last conversation with the deployment (to carry on), or a new one, remembered as its last."""
    entries = list_sessions(deployment, workspace)
    session = entries[0]["id"] if (carry_on and entries) else None
    if session is None:
        session = secrets.token_hex(6)
        record_session(deployment, workspace, session)
    return session
