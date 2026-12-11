# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tools for discovering live local Modulus sessions and sending them messages."""

from __future__ import annotations

import time
from typing import Annotated

from . import state
from .state import NoOneToAsk, ask_person


def _format_age(started_at: float | int | None) -> str:
    if not started_at:
        return "unknown"
    elapsed = max(0, int(time.time() - float(started_at)))
    if elapsed < 60:
        return f"{elapsed}s"
    if elapsed < 3600:
        return f"{elapsed // 60}m"
    hours = elapsed // 3600
    mins = (elapsed % 3600) // 60
    return f"{hours}h{mins}m" if mins else f"{hours}h"


def list_sessions() -> str:
    """List live local Modulus terminal sessions that can receive messages.

    Shows each session's short ID, deployment, folder, Rex pane (if any), tasks,
    and age, marking the current session. No approval is needed.
    """
    from modulus.core.session_bus import current_session_context, list_live_sessions

    sessions = list_live_sessions()
    if not sessions:
        return "No live Modulus sessions found."
    ctx = current_session_context() or {}
    my_sid = ctx.get("session_id") or ""
    lines: list[str] = []
    for entry in sessions:
        sid = str(entry.get("session_id") or "")
        short_id = sid[:8]
        mark = " (this session)" if my_sid and sid == my_sid else ""
        dep = entry.get("deployment") or "unknown"
        folder = entry.get("folder") or ""
        age = _format_age(entry.get("started_at"))
        rex = entry.get("rex_block")
        rex_part = f" · rex:{rex}" if rex else ""
        tasks = entry.get("tasks") or []
        task_parts = []
        for t in tasks:
            tid = t.get("id")
            title = (t.get("title") or "").strip()
            task_parts.append(f"#{tid} {title}".strip() if title else f"#{tid}")
        tasks_str = ", ".join(task_parts) if task_parts else "#1"
        lines.append(f"- {short_id}{mark} [{dep}] {folder}{rex_part} · age {age} · tasks: {tasks_str}")
    return "\n".join(lines)


def send_to_session(
    session: Annotated[str, "Target session ID or unique short ID prefix from list_sessions"],
    text: Annotated[str, "Message text to deliver to the target session"],
    task: Annotated[int | None, "Optional target task number (default: task 1)"] = None,
) -> str:
    """Send a message to another live local Modulus session over its Unix socket.

    Refuses to message the current session. Asks the person for approval the first
    time this chat messages a given target session, then remembers for this chat.
    """
    from modulus.core.session_bus import (
        current_session_context,
        list_live_sessions,
        send_session_message,
    )

    query = (session or "").strip()
    if not query:
        return "Error: session ID is required."
    body = (text or "").strip()
    if not body:
        return "Error: message text cannot be empty."

    ctx = current_session_context() or {}
    my_sid = str(ctx.get("session_id") or "")
    my_task = ctx.get("task_id")
    my_folder = str(ctx.get("folder") or "")

    live = list_live_sessions()
    exact = [e for e in live if str(e.get("session_id") or "") == query]
    matches = exact or [e for e in live if str(e.get("session_id") or "").startswith(query)]
    if not matches:
        return f"Error: no live session matching '{query}'."
    if len(matches) > 1:
        ids = ", ".join(str(e.get("session_id") or "")[:8] for e in matches)
        return f"Error: ambiguous session prefix '{query}' matches multiple sessions: {ids}."

    target = matches[0]
    target_sid = str(target.get("session_id") or "")
    short_target = target_sid[:8]
    target_folder = str(target.get("folder") or "unknown folder")

    if my_sid and target_sid == my_sid:
        return f"Error: cannot send a message to this session itself ({short_target})."

    approval_key = (my_sid, target_sid)
    if approval_key not in state._approved_sessions:
        try:
            answer = ask_person(
                f"Send a message to session {short_target} in {target_folder}?",
                choices=["yes", "no"],
            )
        except NoOneToAsk:
            return "Error: cannot send a message to another session without interactive approval."
        if (answer or "").strip().lower() not in ("yes", "y"):
            return f"Cancelled: user declined to send message to session {short_target}."
        state._approved_sessions.add(approval_key)

    from_info = {"session": my_sid, "task": my_task, "folder": my_folder}
    res = send_session_message(target_sid, body, to_task=task, from_info=from_info)
    if not res.get("ok"):
        return f"Error: {res.get('error', 'failed to deliver message')}"
    delivered_task = res.get("task", 1 if task is None else task)
    return f"Sent message to session {short_target} task #{delivered_task}."
