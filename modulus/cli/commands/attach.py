# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import sys
import time
from collections.abc import Callable

import typer

from modulus.core.session_bus import AttachConnection, find_live_session, list_live_sessions


def _describe(entry: dict) -> str:
    age = max(0, int(time.time() - float(entry.get("started_at") or time.time())))
    tasks = len(entry.get("tasks") or [])
    return f"{entry.get('session_id')}  {entry.get('deployment', '')}  {entry.get('folder', '')}  {tasks} task(s)  {age // 60}m"


def pick_session(ask: Callable[[str], str] = input, interactive: bool | None = None) -> str | None:
    """List live sessions and choose one by number or id prefix."""
    sessions = list_live_sessions()
    if not sessions:
        typer.echo("No live sessions. Start one with `modulus` and try again.")
        return None
    for i, entry in enumerate(sessions, 1):
        typer.echo(f"  {i}. {_describe(entry)}")
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        return None
    answer = ask("Attach to (number or id): ").strip()
    if answer.isdigit() and 1 <= int(answer) <= len(sessions):
        return str(sessions[int(answer) - 1]["session_id"])
    return answer or None


def attach(session: str | None = None, ask: Callable[[str], str] = input, interactive: bool | None = None,
           read_only: bool = False) -> bool:
    """Attach to a live session by id or prefix, or pick one; it can type and answer unless read_only."""
    if session is None:
        session = pick_session(ask, interactive)
        if session is None:
            return False
    entry, error = find_live_session(session)
    if entry is None:
        typer.echo(error)
        return False
    try:
        conn = AttachConnection(str(entry["session_id"]), interactive=not read_only)
    except OSError as exc:
        typer.echo(f"Could not attach: {exc}")
        return False
    from modulus.core.resources.runtime.terminal.attach_app import AttachApp

    AttachApp(conn, read_only=read_only).run()
    conn.close()
    return True
