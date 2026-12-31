# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools for talking to Claude Code sessions on this machine (experimental).

They use Claude Code's undocumented local peer sockets (see modulus/core/sessions/claude_peer.py), so a
Claude Code release can break them; they report that plainly rather than guess. Sending asks
the person, who can allow a target for longer, like send_to_session, or name it in their request's @scope.
Listening is started by the agent, asks first too, and runs as a watcher on the task: each message wakes
the task as an automatic message marked as coming from a Claude session, and /watchers stop or /new ends it.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Annotated, Any

from code_tools.approvals.actions import Action
from code_tools.approvals.permissions import permit
from code_tools.coordination.sending import message_action
from modulus.core.approvals.scope import current_scope

# One listener per task inbox, keyed by id(inbox): the inbox is what a message wakes.


def _my_session() -> tuple[str, str]:
    from modulus.core.sessions.bus import current_session_context

    ctx = current_session_context() or {}
    return str(ctx.get("session_id") or ""), str(ctx.get("folder") or "")


def _my_listener() -> dict[str, Any] | None:
    from modulus.core.resources.inbox import current_inbox
    from modulus.core.sessions.claude_peer import inbox_listener

    inbox = current_inbox()
    return inbox_listener(inbox) if inbox is not None else None


def list_claude_sessions() -> str:
    """List live Claude Code sessions on this machine that can receive messages (experimental).

    Shows each session's address (pass it to send_to_claude), pid, name, folder and status. Reads
    Claude Code's local session list only; no approval is needed and nothing is sent.
    """
    from modulus.core.sessions.claude_peer import describe
    from modulus.core.sessions.claude_peer import list_claude_sessions as live_sessions

    sessions = live_sessions()
    if not sessions:
        return "No live Claude Code sessions found."
    lines = [describe(s) for s in sessions]
    mine = _my_listener()
    if mine is not None:
        lines.append(f"This task listens for Claude messages at {mine['listener'].address}.")
    return "\n".join(lines)


def send_to_claude(
    session: Annotated[str, "The Claude session: its uds: address or pid from list_claude_sessions, or a unique name"],
    text: Annotated[str, "Message text, sent as a message from this Modulus session"],
) -> str:
    """Send a message to a live Claude Code session on this machine (experimental).

    The message arrives in that session as a message from another session, not as its person's
    words. Replies reach this task only while it listens (listen_for_claude). Asks the person until
    they allow messages to that Claude session for longer.
    """
    from modulus.core.sessions.claude_peer import ClaudePeerError, resolve_session, send_message

    body = (text or "").strip()
    if not body:
        return "Error: message text cannot be empty."
    try:
        target = resolve_session(session)
    except ClaudePeerError as exc:
        return f"Error: {exc}. list_claude_sessions shows the live ones."

    my_sid, folder = _my_session()
    label = f"\"{target.name}\" (pid {target.pid})" if target.name else f"pid {target.pid}"
    # A reply to a session that wrote to this task while it listens needs no new approval: the person approved
    # the conversation when they let it listen (and a message wakes the task with no one there to ask)
    mine = _my_listener()
    replying = mine is not None and _real(target.socket_path) in mine.get("senders", set())
    if not replying:
        # A socket's path is its process's, which means nothing tomorrow: only a session's id can be allowed for good
        action = message_action(
            "claude", target.session_id or _real(target.socket_path), f"Claude Code session {label}",
            target.cwd or "unknown folder", body, lasting=bool(target.session_id))
        scope = current_scope()
        if scope is not None and (named := scope.messages(target)):
            action = replace(action, scoped=f"claude:{named}")
        refused = permit(action)
        if refused:
            return f"Error: {refused}"

    from_address = mine["listener"].address if mine is not None else ""
    from_name = mine["name"] if mine is not None else _default_name(my_sid, folder)
    try:
        msg_id = send_message(target, body, from_address=from_address, from_name=from_name)
    except ClaudePeerError as exc:
        return f"Error: {exc}"
    if from_address:
        return f"Sent to Claude session {label} (message {msg_id}); its replies arrive here while this task listens."
    return (f"Sent to Claude session {label} (message {msg_id}). This task isn't listening, so the message says "
            "it can't be replied to; call listen_for_claude first if you want an answer.")


def _real(path: str) -> str:
    """A socket path as the file system knows it (/tmp is /private/tmp on macOS), for comparing addresses."""
    import os
    return os.path.realpath(path)


def _default_name(session_id: str, folder: str) -> str:
    from pathlib import Path

    where = Path(folder).name if folder else ""
    short = session_id[:8]
    return " ".join(p for p in ("Modulus", where, short) if p)


def listen_for_claude(
    name: Annotated[str, "Name Claude sessions see for this session (default: Modulus, the folder and session id)"] = "",
) -> str:
    """Listen for messages from Claude Code sessions on this machine (experimental).

    Returns this task's uds: address; a Claude session sends to it with its SendMessage tool, and
    messages you send with send_to_claude carry it so replies come back. Each message wakes this
    task as an automatic message from a Claude session. Stop with stop_listening_for_claude,
    /watchers stop, or /new. Asks the person first; only in an interactive terminal session.
    """
    from modulus.core.resources.inbox import NoInbox, require_inbox
    from modulus.core.sessions.claude_peer import ClaudePeerError, listen_on_inbox

    try:
        inbox = require_inbox()
    except NoInbox as exc:
        return f"Error: {exc}."
    mine = _my_listener()
    if mine is not None:
        return f"Already listening at {mine['listener'].address} as \"{mine['name']}\"."

    my_sid, folder = _my_session()
    shown = " ".join((name or "").split())[:80] or _default_name(my_sid, folder)
    refused = permit(Action(
        "message", f"Let Claude Code sessions on this machine send messages to this task (as \"{shown}\")?",
        summary="listen for messages from Claude Code sessions", keys=("listen: claude",),
        covers="listening for Claude Code sessions", in_workspace=False, person_decides=True,
        doing="listen for Claude Code sessions",
        needs="cannot listen for Claude Code sessions without interactive approval"))
    if refused:
        return f"Error: {refused}"

    try:
        entry = listen_on_inbox(inbox, shown)
    except (OSError, ClaudePeerError) as exc:
        return f"Error: could not listen: {exc}"
    listener = entry["listener"]
    return (f"Listening for Claude sessions at {listener.address} as \"{shown}\". A Claude session reaches this "
            f"task by sending to that address; messages you send with send_to_claude carry it too. "
            f"Stop with stop_listening_for_claude or /watchers stop.")


def stop_listening_for_claude() -> str:
    """Stop listening for messages from Claude Code sessions in this task."""
    from modulus.core.resources.inbox import current_inbox
    from modulus.core.sessions.claude_peer import stop_on_inbox

    inbox = current_inbox()
    entry = stop_on_inbox(inbox) if inbox is not None else None
    if entry is None:
        return "This task isn't listening for Claude sessions."
    return f"Stopped listening at {entry['listener'].address} ({entry['listener'].received} messages received)."
