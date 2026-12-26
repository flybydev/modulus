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
    and age, marking the current session, then the questions of its workers that wait for an
    answer. No approval is needed.
    """
    from modulus.core import reports
    from modulus.core.resources.runtime.terminal.activity import background_text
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
        link = str(entry.get("reports_to") or "")
        link_part = f" · reports to {link[:8]}" if link else ""
        tasks = entry.get("tasks") or []
        task_parts = []
        for t in tasks:
            tid = t.get("id")
            title = (t.get("title") or "").strip()
            behind = background_text(t.get("shell_count"), t.get("monitor_count"))
            task_parts.append(" ".join(part for part in (f"#{tid}", title, behind) if part))
        tasks_str = ", ".join(task_parts) if task_parts else "#1"
        lines.append(f"- {short_id}{mark} [{dep}] {folder}{rex_part}{link_part} · age {age} · tasks: {tasks_str}")
    waiting = [r for r in reports.pending(my_sid) if r.standing] if my_sid else []
    if waiting:
        lines.append("Waiting for an answer (answer_session):")
        lines += [f"- question {r.id} from {r.worker[:8]}, asked {_format_age(r.created)} ago: {r.summary}"
                  + (" (left to the person)" if r.left else "") for r in waiting]
    return "\n".join(lines)


def _opened_here(entry: dict) -> bool:
    """Whether a live session is this one's worker: it reports to this session (which holds after this one restarts),
    or runs in a Rex pane this session opened (open_terminal)."""
    from modulus.core.session_bus import current_session_context

    from .rex import _rex_panes

    mine = str((current_session_context() or {}).get("session_id") or "")
    if mine and entry.get("reports_to") == mine:
        return True
    block = str(entry.get("rex_block") or "")
    tail = block.rsplit(":", 1)[-1]
    return bool(tail) and any(str(p).rsplit(":", 1)[-1] == tail for p in _rex_panes)


def _in_pane(worker: dict, other_than: str, wait: float = 5.0, mine: str | None = None) -> dict | None:
    """The live session now running where `worker` (its registry entry) ran, other than session `other_than`: /new
    starts a new session (and ID) in the same pane, so a worker is followed by its Rex pane, or by its process when
    it has none. Waits up to `wait` seconds for it to appear."""
    from modulus.core.session_bus import current_session_context, list_live_sessions

    def where(entry: dict) -> tuple[str, object]:
        tail = str(entry.get("rex_block") or "").rsplit(":", 1)[-1]
        return ("pane", tail) if tail else ("process", entry.get("pid"))
    # A watcher's thread has no session context: it passes the session it belongs to
    mine = mine if mine is not None else str((current_session_context() or {}).get("session_id") or "")
    deadline = time.monotonic() + wait
    while True:
        for entry in list_live_sessions():
            if where(entry) == where(worker) and str(entry.get("session_id") or "") not in (other_than, mine):
                return entry
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def _find_session(query: str) -> tuple[dict | None, str]:
    """The live session `query` names (an ID or a unique prefix), or None and why not."""
    from modulus.core.session_bus import list_live_sessions

    live = list_live_sessions()
    exact = [e for e in live if str(e.get("session_id") or "") == query]
    matches = exact or [e for e in live if str(e.get("session_id") or "").startswith(query)]
    if not matches:
        return None, f"Error: no live session matching '{query}'."
    if len(matches) > 1:
        ids = ", ".join(str(e.get("session_id") or "")[:8] for e in matches)
        return None, f"Error: ambiguous session prefix '{query}' matches multiple sessions: {ids}."
    return matches[0], ""


def send_to_session(
    session: Annotated[str, "Target session ID or unique short ID prefix from list_sessions"],
    text: Annotated[str, "Message text to deliver to the target session"],
    task: Annotated[int | None, "Optional target task number (default: task 1)"] = None,
    fresh: Annotated[bool, "For a session you started: begin a new conversation first (/new), so a new task doesn't "
                           "carry the last one's history"] = False,
) -> str:
    """Send a message to another live local Modulus session over its Unix socket.

    To a worker (a session that reports to this one, or runs in a Rex pane it opened), the message is a request of its
    own, as if typed there: it waits its turn when the worker is busy, and is never lost in a running request. To any
    other session it is data marked as from this session, and the first message to it asks the person.
    Refuses to message the current session.
    """
    from modulus.core.session_bus import current_session_context, send_session_message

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

    target, problem = _find_session(query)
    if target is None:
        return problem
    target_sid = str(target.get("session_id") or "")
    short_target = target_sid[:8]
    target_folder = str(target.get("folder") or "unknown folder")

    if my_sid and target_sid == my_sid:
        return f"Error: cannot send a message to this session itself ({short_target})."

    if _opened_here(target):
        # A worker this session started takes its messages as its person's own requests, as `modulus send` does
        from modulus.core.session_bus import AttachConnection

        to_task = 1 if task is None else task

        def send(sid: str, message: str) -> dict:
            connection = AttachConnection(sid)
            try:
                return connection.send_and_wait(to_task, message)
            finally:
                connection.close()
        renamed = ""
        try:
            if fresh:
                try:
                    send(target_sid, "/new")
                except TimeoutError:
                    raise
                except OSError:
                    # /new ends the session it was sent to, which can close the connection before it confirms:
                    # whether it took is seen next, by the new session appearing in the pane
                    pass
                # /new starts a new session in the same pane: send the task there
                after = _in_pane(target, other_than=target_sid)
                if after is None:
                    return (f"Error: session {short_target} started a new conversation, but its new session didn't "
                            "appear; list_sessions shows it")
                target_sid = str(after.get("session_id") or "")
                renamed = f" (its new session is {target_sid[:8]}: use that ID from now on)"
            outcome = send(target_sid, body)
        except (OSError, TimeoutError) as exc:
            return f"Error: session {short_target} didn't confirm the message: {exc}"
        how = "queued: it starts when the current request ends" if outcome.get("queued") else "started"
        return (f"Sent to session {target_sid[:8]} task #{to_task} as a request ({how})"
                + (", in a new conversation" if fresh else "") + renamed
                + ". watch_session wakes you when it finishes or asks; it follows the pane through /new.")
    if fresh:
        return "Error: fresh=true is only for a session you started (in a pane you opened with open_terminal)."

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


def answer_session(
    session: Annotated[str, "The worker's session ID, or a unique prefix, as its question says"],
    question_id: Annotated[str, "The question's ID"],
    answer: Annotated[str, "One of its choices, a choice's number, or words of your own"] = "",
    pass_up: Annotated[bool, "Leave the question to the person instead, and notify them"] = False,
) -> str:
    """Answer a question of a worker: a session that reports to this one, whose questions wake you.

    The answer counts as the person's own, so read the whole question first and approve only what they would. It
    needs no approval, also in an automatic turn. It answers that question only: one that was answered or withdrawn
    meanwhile is refused. A dangerous command, or reading what may hold secrets, only the person can allow: decline it, or
    pass it up. A question that's passed up stays open in the worker's own pane, and in list_sessions.
    """
    from modulus.core import reports
    from modulus.core.resources.human import pick
    from modulus.core.resources.notify import current_notifier
    from modulus.core.session_bus import AttachConnection, current_session_context

    me = str((current_session_context() or {}).get("session_id") or "")
    wanted, asked_id = (session or "").strip(), (question_id or "").strip()
    report = next((r for r in reports.pending(me) if r.standing and r.id == asked_id), None) if me else None
    if report is None:
        return (f"Error: no question {asked_id!r} waits for this session: it was answered or withdrawn, or its session "
                "doesn't report to this one. Nothing was answered.")
    if not wanted or not report.worker.startswith(wanted):
        return f"Error: question {asked_id} is from session {report.worker}, not {wanted!r}. Nothing was answered."
    short = report.worker[:8]
    if pass_up:
        if not reports.leave(me, asked_id):
            return f"Question {asked_id} was answered or withdrawn meanwhile: there's nothing to pass up."
        notifier = current_notifier()
        told, how = notifier.notify_from_tool(f"Session {short} needs your answer: {report.summary}", "high") \
            if notifier is not None else (False, "no notifications here")
        where = f"Rex pane {report.pane}" if report.pane else f"`modulus attach {short}`"
        return (f"Left question {asked_id} to the person, who can answer it in {where}. "
                + ("They were notified." if told else f"They were NOT notified ({how}): say it in your reply."))
    if not (answer or "").strip():
        return "Error: give an answer, or pass_up=true to leave the question to the person."
    try:
        connection = AttachConnection(report.worker)
    except OSError as exc:
        return f"Error: couldn't reach session {short}: {exc}. The question wasn't answered."
    try:
        asked = next((q for q in connection.snapshot.get("questions") or [] if q.get("id") == asked_id), None)
        accepted, picked = False, ""
        if asked is not None:
            picked = pick(answer, asked.get("choices"))
            if asked.get("person_only") and picked.lower().startswith("yes"):
                return (f"Error: only the person can say yes to question {asked_id} (a dangerous command, or what may "
                        "hold secrets). It's still open: answer no, or use pass_up=true.")
            accepted = connection.answer_and_wait(asked_id, picked)
    except OSError as exc:
        return f"Error: session {short} didn't confirm the answer: {exc}. list_sessions shows whether it's still open."
    finally:
        connection.close()
    reports.close(me, asked_id)
    if not accepted:
        return f"Not accepted: question {asked_id} was answered by someone else first, or withdrawn."
    return f"Answered question {asked_id} of session {short}: {picked}"


def watch_session(
    session: Annotated[str, "Session ID or unique short ID prefix from list_sessions"],
) -> str:
    """Wake this task when another live session finishes a request, asks a question, or closes.

    Use it instead of timers to follow a worker: call it, then end your reply. It keeps watching until the session
    closes, following the worker's pane through /new; /watchers lists it and can cancel it.
    """
    import threading

    from modulus.core.resources.inbox import require_inbox
    from modulus.core.resources.runtime.terminal.activity import background_text
    from modulus.core.session_bus import AttachConnection, current_session_context

    target, problem = _find_session((session or "").strip())
    if target is None:
        return problem
    target_sid = str(target.get("session_id") or "")
    short = target_sid[:8]
    me = str((current_session_context() or {}).get("session_id") or "")
    if target_sid == me:
        return "Error: this session can't watch itself."
    inbox = require_inbox()
    try:
        connection = AttachConnection(target_sid, interactive=False)
    except OSError as exc:
        return f"Error: couldn't reach session {short}: {exc}"
    stopped = threading.Event()
    current = {"connection": connection}
    followed = bool(target.get("rex_block")) or _opened_here(target)

    def cancel() -> None:
        stopped.set()
        current["connection"].close()
    meta = {"session": target_sid}
    watch, generation = inbox.register(cancel, kind="session", meta=meta,
                                       label=lambda: f"session {meta['session'][:8]}: finishes, asks or closes")
    asked = {str(q.get("id")) for q in connection.snapshot.get("questions") or [] if isinstance(q, dict)}
    # Requests that ended, by task and time: the snapshot and the stream can both hold one that ends while attaching
    told = {(d.get("task"), d.get("at")) for d in connection.snapshot.get("finished") or []}

    def wake(text: str) -> None:
        if not stopped.is_set():
            watch.event(text)
            inbox.deliver(f"[automatic] session {target_sid[:8]} {text}", generation)

    def finished(message: dict) -> None:
        ended = (message.get("task"), message.get("at"))
        # A session on an older version gives no time: its requests are only in the stream, once
        if ended[1] is not None and ended in told:
            return
        told.add(ended)
        said = str(message.get("result") or message.get("error") or "").strip()
        left = background_text(message.get("shell_count"), message.get("monitor_count"))
        wake(f"task #{message.get('task')} finished ({message.get('status')}{f' {left}' if left else ''})"
             + (f": {said[:600]}" if said else ""))

    def follow() -> None:
        nonlocal target_sid
        ended = ""
        try:
            while not stopped.is_set():
                ended = _follow(current["connection"])
                if "session ended" not in ended or not followed:
                    break
                # /new started a new session in the same pane: keep following the worker there
                after = _in_pane(target, other_than=target_sid, mine=me)
                if after is None:
                    break
                target_sid = meta["session"] = str(after.get("session_id") or "")
                try:
                    current["connection"] = AttachConnection(target_sid, interactive=False)
                except OSError:
                    break
                asked.update(str(q.get("id")) for q in current["connection"].snapshot.get("questions") or []
                             if isinstance(q, dict))
                # A short request can end before this attached to the new session
                for done in current["connection"].snapshot.get("finished") or []:
                    finished(done)
            if not stopped.is_set():
                wake("closed, or stopped sending events")
                watch.end("its session closed" if "session ended" in ended else f"it lost the session ({ended})")
        except Exception as exc:
            watch.fail(exc)
        finally:
            current["connection"].close()

    def _follow(conn) -> str:
        """Wake on what the session does until its stream ends; returns how it ended."""
        for message in conn.messages():
            if stopped.is_set():
                return "stopped"
            kind = message.get("type")
            if kind == "task_done":
                finished(message)
            elif kind == "closed":
                return str(message.get("message") or "closed")
            # A finished request's event counts its questions (a number): only a snapshot lists them
            listed = message.get("questions")
            for question in ([message] if kind == "question" else listed if isinstance(listed, list) else []):
                qid = str(question.get("id")) if isinstance(question, dict) else ""
                if qid and qid not in asked:
                    asked.add(qid)
                    what = question.get("summary") or question.get("question") or ""
                    wake(f"asks ({question.get('kind') or 'question'} {qid}): {str(what)[:600]} "
                         f"(answer with `modulus answer {target_sid[:8]} {qid} \"...\"`)")
        return "the connection was lost"
    threading.Thread(target=follow, name=f"watch-session-{short}", daemon=True).start()
    return (f"Watching session {short}: you'll be woken when it finishes a request, asks something, or closes. "
            "End your reply now.")
