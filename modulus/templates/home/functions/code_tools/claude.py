# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools for talking to Claude Code sessions on this machine (experimental).

They use Claude Code's undocumented local peer sockets (see modulus/core/claude_peer.py), so a
Claude Code release can break them; they report that plainly rather than guess. Sending asks
the person the first time per target, like send_to_session. Listening is started by the agent,
asks first too, and runs as a watcher on the task: each message wakes the task as an automatic
message marked as coming from a Claude session, and /watchers stop or /new ends it.
"""

from __future__ import annotations

import threading
from typing import Annotated, Any

from . import state
from .state import NoOneToAsk, ask_person

# One listener per task inbox, keyed by id(inbox): the inbox is what a message wakes.
_listeners: dict[int, dict[str, Any]] = {}
_listeners_lock = threading.Lock()


def _my_session() -> tuple[str, str]:
    from modulus.core.session_bus import current_session_context

    ctx = current_session_context() or {}
    return str(ctx.get("session_id") or ""), str(ctx.get("folder") or "")


def _my_listener() -> dict[str, Any] | None:
    from modulus.core.resources.inbox import current_inbox

    inbox = current_inbox()
    if inbox is None:
        return None
    with _listeners_lock:
        entry = _listeners.get(id(inbox))
    if entry is not None and not entry["listener"].running:
        return None
    return entry


def list_claude_sessions() -> str:
    """List live Claude Code sessions on this machine that can receive messages (experimental).

    Shows each session's address (pass it to send_to_claude), pid, name, folder and status. Reads
    Claude Code's local session list only; no approval is needed and nothing is sent.
    """
    from modulus.core.claude_peer import describe
    from modulus.core.claude_peer import list_claude_sessions as live_sessions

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
    words. Replies reach this task only while it listens (listen_for_claude). Asks the person the
    first time this chat messages a given Claude session.
    """
    from modulus.core.claude_peer import ClaudePeerError, resolve_session, send_message

    body = (text or "").strip()
    if not body:
        return "Error: message text cannot be empty."
    try:
        target = resolve_session(session)
    except ClaudePeerError as exc:
        return f"Error: {exc}. list_claude_sessions shows the live ones."

    my_sid, folder = _my_session()
    label = f"\"{target.name}\" (pid {target.pid})" if target.name else f"pid {target.pid}"
    approval_key = (my_sid, "claude:" + target.socket_path)
    # A reply to a session that wrote to this task while it listens needs no new approval: the person approved
    # the conversation when they let it listen (and a message wakes the task with no one there to ask)
    mine = _my_listener()
    replying = mine is not None and _real(target.socket_path) in mine.get("senders", set())
    if approval_key not in state._approved_sessions and not replying:
        try:
            answer = ask_person(f"Send a message to Claude Code session {label} in {target.cwd or 'unknown folder'}?",
                                choices=["yes", "no"])
        except NoOneToAsk:
            return "Error: cannot send a message to a Claude session without interactive approval."
        if (answer or "").strip().lower() not in ("yes", "y"):
            return f"Cancelled: user declined to send a message to Claude session {label}."
        state._approved_sessions.add(approval_key)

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
    from modulus.core.claude_peer import ClaudePeerError, ClaudePeerListener, format_incoming
    from modulus.core.resources.inbox import NoInbox, require_inbox

    try:
        inbox = require_inbox()
    except NoInbox as exc:
        return f"Error: {exc}."
    mine = _my_listener()
    if mine is not None:
        return f"Already listening at {mine['listener'].address} as \"{mine['name']}\"."

    my_sid, folder = _my_session()
    shown = " ".join((name or "").split())[:80] or _default_name(my_sid, folder)
    try:
        answer = ask_person(f"Let Claude Code sessions on this machine send messages to this task (as \"{shown}\")?",
                            choices=["yes", "no"])
    except NoOneToAsk:
        return "Error: cannot listen for Claude sessions without interactive approval."
    if (answer or "").strip().lower() not in ("yes", "y"):
        return "Cancelled: user declined to listen for Claude sessions."

    gen_ref: list[int] = []

    senders: set[str] = set()

    def on_message(msg: Any) -> None:
        if msg.sender.startswith("uds:"):
            senders.add(_real(msg.sender[4:]))
        inbox.deliver(format_incoming(msg), generation=gen_ref[0] if gen_ref else None)

    listener = ClaudePeerListener(on_message)
    try:
        listener.start()
    except (OSError, ClaudePeerError) as exc:
        return f"Error: could not listen: {exc}"

    def label() -> str:
        return f"Claude peer listener {listener.address} ({listener.received} received)"

    def cancel() -> None:
        listener.stop()
        with _listeners_lock:
            if _listeners.get(id(inbox), {}).get("listener") is listener:
                _listeners.pop(id(inbox), None)

    try:
        unregister, gen = inbox.register(cancel, kind="claude_peer", label=label,
                                         meta={"address": listener.address})
    except ValueError as exc:
        listener.stop()
        return f"Error: {exc}"
    gen_ref.append(gen)
    with _listeners_lock:
        _listeners[id(inbox)] = {"listener": listener, "name": shown, "unregister": unregister, "senders": senders}
    return (f"Listening for Claude sessions at {listener.address} as \"{shown}\". A Claude session reaches this "
            f"task by sending to that address; messages you send with send_to_claude carry it too. "
            f"Stop with stop_listening_for_claude or /watchers stop.")


def stop_listening_for_claude() -> str:
    """Stop listening for messages from Claude Code sessions in this task."""
    mine = _my_listener()
    if mine is None:
        return "This task isn't listening for Claude sessions."
    mine["listener"].stop()
    mine["unregister"]()
    from modulus.core.resources.inbox import current_inbox

    inbox = current_inbox()
    with _listeners_lock:
        if inbox is not None:
            _listeners.pop(id(inbox), None)
    return f"Stopped listening at {mine['listener'].address} ({mine['listener'].received} messages received)."
