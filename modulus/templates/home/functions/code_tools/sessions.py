# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tools for discovering live local Modulus sessions and sending them messages."""

from __future__ import annotations

import threading
import time
from typing import Annotated, Literal

from code_tools.ownership import overlaps
from code_tools.permissions import Action, _first_lines, permit

# Held while a watch is looked up and added, so two calls at once don't both add one
_adding_watch = threading.Lock()
# How long to wait before each try to reach a watched session again, in seconds
REATTACH_AFTER = (0.2, 1.0, 3.0)
# The most text a request with files in it may have, in bytes: the message has to fit on the socket
MAX_BRIEF_BYTES = 24 * 1024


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
    from modulus.core import protocol, reports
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
        mark = (f" {entry['name']}" if entry.get("name") else "") + (" (this session)" if my_sid and sid == my_sid else "")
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
    waiting = [r for r in reports.pending(my_sid) if r.standing and r.kind == protocol.QUESTION] if my_sid else []
    if waiting:
        lines.append("Waiting for an answer (answer_session):")
        lines += [f"- question {r.id} from {r.worker[:8]}, asked {_format_age(r.created)} ago: {r.summary}"
                  + (f" (passed up to {str(r.data['passed_to'])[:8]})" if r.data.get("passed_to") else
                     " (left to the person)" if r.left else "") for r in waiting]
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
    """The live session now running where `worker` (its registry entry) ran, other than session `other_than`: before
    0.63, /new starts a new session (and ID) in the same pane, so a worker is followed by its Rex pane, or by its process
    when it has none. Waits up to `wait` seconds for it to appear."""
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
    """The live session `query` names (its ID, name or conversation, or a unique prefix), or None and why not."""
    from modulus.core.addresses import match
    from modulus.core.session_bus import list_live_sessions

    matches = match(list_live_sessions(), query)
    if not matches:
        return None, f"Error: no live session matching '{query}'."
    if len(matches) > 1:
        ids = ", ".join(str(e.get("session_id") or "")[:8] for e in matches)
        return None, f"Error: ambiguous session prefix '{query}' matches multiple sessions: {ids}."
    return matches[0], ""


def message_action(kind: str, target: str, named: str, where: str, text: str, lasting: bool = True) -> Action:
    """
    The action of sending `text` to another session, for `permit`: `kind` ("session", "claude") and `target` say which
    one a remembered answer covers, `named` is how the person knows it. The person decides, never the classifier: the
    session acts on what it's told, and nothing here shows what that does.
    """
    return Action(
        "message", f"Send a message to {named} in {where}?\n\n{_first_lines(text)}", summary=f"send a message to {named}",
        change=text, keys=(f"message: {kind} {target}",), covers=f"messages to {named}", in_workspace=False,
        lasting=lasting, person_decides=True, doing=f"send a message to {named}",
        needs=f"cannot send a message to {named} without interactive approval")


def send_to_session(
    session: Annotated[str, "Target session ID or unique short ID prefix from list_sessions"],
    text: Annotated[str, "Message text to deliver to the target session"],
    task: Annotated[int | None, "Optional target task number (default: task 1)"] = None,
    fresh: Annotated[bool, "For a session you started: begin a new conversation first (/new), so a new task doesn't "
                           "carry the last one's history"] = False,
    priority: Annotated[Literal["now", "next", "idle"] | None,
                        "now: a note about the work under way, read at the running agent's next step; next: a request before "
                        "others that wait, but after the person's; idle: once nothing else waits"] = None,
    brief_files: Annotated[list[str] | None, "For a worker: files to put in the request, such as a design note it can't "
                                             "read itself"] = None,
    files: Annotated[list[str] | None, "For a worker: the files that are its own in this work, as paths or globs from the "
                                       "repository's top folder"] = None,
    max_cost: Annotated[float, "For a worker: the dollars its work on this may cost, over all requests until the next "
                               "brief or a fresh conversation (0: no limit)"] = 0,
    max_minutes: Annotated[float, "The same in minutes of working time, without what it waits for answers (0: no "
                                  "limit)"] = 0,
) -> str:
    """Send a message to another live local Modulus session over its Unix socket.

    To a worker (a session that reports to this one, or runs in a Rex pane it opened), the message is a request of its
    own, as if typed there: it waits its turn when the worker is busy, and is never lost in a running request. To any
    other session it is data marked as from this session, and the person is asked until they allow that session for longer.
    The message is kept until it's handled, also when the session restarts. Refuses to message the current session.
    For a note about what a worker is doing right now, use priority=now: without it, or with next, the note comes only
    after the task it's about. The reply says when the message is read; withdraw_message takes back one that waits.

    max_cost and max_minutes give a worker that reports to this session a brief. It's told at 80% of a limit; once one is
    used up it asks here whether to raise it, and without a yes it stops. What it has then stays on its branch, also in
    later requests, until the raised work is finished or you send a request that says "Merge it." and nothing else.
    max_cost does nothing on a subscription, where calls have no price: use max_minutes there.
    files are part of the brief too: while that worker is at work, another worker of yours is asked about before it edits one,
    and the outcome names what was changed outside them. They allow nothing. Give a file to two workers to let them share it.
    """
    from modulus.core import brief
    from modulus.core.protocol import MESSAGE_BRIEF, SESSION_ADDRESS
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

    if priority not in (None, "now", "next", "idle"):
        return f"Error: priority is now, next or idle, not {priority!r}."
    from_info = {"session": my_sid, "task": my_task, "folder": my_folder}
    # A request never reaches the agent that's at work, a note from another session does. A command is always a request
    note = priority == "now" and not fresh and not body.startswith(("/", "!")) and _at_work(target, 1 if task is None else task)

    fields = {name: value for name, value in (("files", files), ("max_cost", max_cost), ("max_minutes", max_minutes)) if value}
    unbriefed = shared = ""
    if fields or brief_files:
        if not my_sid or target.get("reports_to") != my_sid:
            return f"Error: brief_files, files, max_cost and max_minutes are for a worker, and session {short_target} doesn't " \
                   "report to this one. Nothing was sent."
        if note or body.startswith(("/", "!")):
            return "Error: brief_files, files, max_cost and max_minutes come with a request, not with a note or a command. " \
                   "Nothing was sent."
        try:
            limits = brief.read(fields)[0]
            body += _with_files(brief_files or [])
        except (OSError, ValueError) as exc:
            return f"Error: {exc}. Nothing was sent."
        if fields and MESSAGE_BRIEF not in (target.get("capabilities") or []):
            body += f"\n\n{limits.as_prose()}\nNothing stops you at them: keep to them yourself."
            what = " and ".join(part for part in ("files" if files else "", "limits" if max_cost or max_minutes else "") if part)
            unasked = ", nor asks other workers before they edit its files" if files else ""
            fields, unbriefed = {}, (f". Its {what} are only in the text, and nothing holds it to them{unasked}: that session "
                                     "runs an older Modulus, which can't take a brief")
        elif files:
            shared = overlaps(list(limits.files), target, my_sid)
        if (size := len(body.encode())) > MAX_BRIEF_BYTES:
            return (f"Error: the request has {size:,} bytes with its files, more than the {MAX_BRIEF_BYTES:,} it may have. "
                    "Nothing was sent: send less, or name the files it can read itself.")

    if _opened_here(target) and not note:
        # A worker this session started takes its messages as its person's own requests, as `modulus send` does
        from modulus.core.session_bus import AttachConnection

        to_task = 1 if task is None else task

        stays = SESSION_ADDRESS in (target.get("capabilities") or [])

        def send(sid: str, message: str, given: dict | None = None) -> dict:
            connection = AttachConnection(sid)
            try:
                # /new has the priority of the task that follows it, or that could come before it
                return connection.send_and_wait(to_task, message,
                                                priority=priority or "" if stays or message != "/new" else "",
                                                brief=given)
            finally:
                connection.close()
        renamed = ""
        try:
            if fresh and stays:
                send(target_sid, "/new")
            elif fresh:
                try:
                    send(target_sid, "/new")
                except TimeoutError:
                    raise
                except OSError:
                    # /new ends the session it was sent to, which can close the connection before it confirms:
                    # whether it took is seen next, by the new session appearing in the pane
                    pass
                # In 0.62 and earlier, /new starts a new session in the same pane: send the task there
                after = _in_pane(target, other_than=target_sid)
                if after is None:
                    return (f"Error: session {short_target} started a new conversation, but its new session didn't "
                            "appear; list_sessions shows it")
                target_sid = str(after.get("session_id") or "")
                renamed = f" (its new session is {target_sid[:8]}: use that ID from now on)"
            outcome = send(target_sid, body, fields)
        except (OSError, TimeoutError) as exc:
            return f"Error: session {short_target} didn't confirm the message: {exc}"
        # A reply that came late can find the message over already
        over = {"done": "handled already", "withdrawn": "withdrawn",
                "dropped": f"it won't run: {outcome.get('why') or 'it was dropped'}"}
        how = (_when(outcome) if outcome.get("queued") else
               over.get(str(outcome.get("state")), "started"))
        return (f"Sent to session {target_sid[:8]} task #{to_task} as a request ({how})"
                + (", in a new conversation" if fresh else "") + _kept(outcome) + renamed + _ignored(outcome, priority)
                + unbriefed + shared + _unknown_fields(outcome)
                + (". It reports to this session: how the request ends arrives here by itself."
                   if my_sid and target.get("reports_to") == my_sid else
                   ". watch_session wakes you when it finishes or asks; it follows the pane through /new."))
    if fresh:
        return "Error: fresh=true is only for a session you started (in a pane you opened with open_terminal)."

    if not _opened_here(target):
        refused = permit(message_action("session", target_sid, f"session {short_target}", target_folder, body))
        if refused:
            return f"Error: {refused}"

    res = send_session_message(target_sid, body, to_task=task, from_info=from_info, priority=priority or "")
    if not res.get("ok"):
        return f"Error: {res.get('error', 'failed to deliver message')}"
    delivered_task = res.get("task", 1 if task is None else task)
    how = ""
    if note:
        # Also to an older session: that's what it does with every message
        how = (" (its agent reads it at its next step, as a note from this session. If the running request ends first, it's a "
               "request of its own, after what the person queued)" if res.get("priority") else
               " (its agent reads it at its next step, as a note from this session. If the running request ends first, it's a "
               "request of its own, after what is queued)")
    elif res.get("priority"):
        how = f" ({_when(res) if res.get('queued') or res.get('ahead') else 'it starts now'})"
    return (f"Sent message to session {short_target} task #{delivered_task}{how}{_kept(res)}"
            f"{'' if note else _ignored(res, priority)}.")


def withdraw_message(
    session: Annotated[str, "The session it was sent to: its ID or a unique prefix, or the whole ID when it has closed"],
    message_id: Annotated[str, "The message's ID, from send_to_session's reply"],
) -> str:
    """Take back a message this session sent with send_to_session and that still waits, so that it never runs.

    For one that's outdated or went to the wrong session; also when that session has closed. One that has started goes on:
    the reply says so. Needs no approval.
    """
    from modulus.core import messages
    from modulus.core.session_bus import current_session_context
    from modulus.core.session_bus import withdraw_message as withdraw

    query, message_id = (session or "").strip(), (message_id or "").strip()
    target, problem = _find_session(query)
    if target is None and not (messages.valid_id(query) and (messages.folder() / query).is_dir()):
        return f"{problem} For one that has closed, give its whole ID."
    sid = str(target.get("session_id")) if target is not None else query
    try:
        stands = withdraw(sid, message_id, str((current_session_context() or {}).get("session_id") or ""))
    except (OSError, ValueError) as exc:
        return f"Error: message {message_id} wasn't withdrawn: {exc}"
    return f"Message {message_id}: " + {
        messages.WITHDRAWN: "withdrawn, it won't run.",
        messages.STARTED: "not withdrawn, session " + sid[:8] + " has started on it. To change what it does, send it a note "
                          "with priority=now.",
        messages.DONE: "not withdrawn, it was handled already.",
        messages.DROPPED: f"it wasn't going to run any more: {stands.get('why') or 'it was dropped'}.",
    }.get(str(stands.get("state")), f"it is {stands.get('state')}.")


def _at_work(entry: dict, task: int) -> bool:
    """Whether a request runs in a session's task, from its registry entry."""
    return any(t.get("id") == task and t.get("state") in ("running", "blocked") for t in entry.get("tasks") or [])


def _when(reply: dict) -> str:
    """When a message that waits has its turn, from the reply to it."""
    if not reply.get("priority"):
        return "queued: it starts when the current request ends"
    ahead = int(reply.get("ahead") or 0)
    others = f" and {ahead} message{'' if ahead == 1 else 's'} before it" if ahead else ""
    last = ", and once nothing else waits" if reply["priority"] == "idle" else ""
    return f"queued: the agent doesn't see it during the current request, it starts after that{others}{last}"


def _ignored(reply: dict, priority: str | None) -> str:
    """What to say when a priority wasn't applied."""
    if not priority or reply.get("priority") or reply.get("state") in ("done", "dropped", "withdrawn"):
        return ""
    return f", priority {priority} not applied: that session runs an older Modulus"


def _unknown_fields(reply: dict) -> str:
    ignored = (reply.get("brief") or {}).get("ignored")
    return f". It doesn't know these fields of the brief, and ignores them: {', '.join(ignored)}" if ignored else ""


def _with_files(paths: list[str]) -> str:
    """The text of files for the end of a request, read as read_file does: the person is asked for what may hold secrets."""
    from code_tools.files import may_read
    from modulus.core.brief import FILES_HEAD

    parts = []
    for path in paths:
        file = may_read(path)
        if file.stat().st_size > MAX_BRIEF_BYTES:
            raise ValueError(f"{path} has more than {MAX_BRIEF_BYTES:,} bytes")
        try:
            parts.append(f"### {path}\n\n{file.read_bytes().decode().strip()}")
        except UnicodeDecodeError:
            raise ValueError(f"{path} isn't a text file") from None
    return "\n\n".join([f"\n\n{FILES_HEAD}", *parts]) if parts else ""


def _kept(reply: dict) -> str:
    if reply.get("id"):
        return f", message id {reply['id']}"
    return ", not kept on disk: that session runs an older Modulus, and loses it if it closes first"


def answer_session(
    session: Annotated[str, "The worker's session ID, or a unique prefix, as its question says"],
    question_id: Annotated[str, "The question's ID"],
    answer: Annotated[str, "One of its choices, a choice's number, or words of your own"] = "",
    pass_up: Annotated[bool, "Leave the question to the session this one reports to, or, when it reports to none, to the "
                             "person, who is notified"] = False,
) -> str:
    """Answer a question of a worker: a session that reports to this one, whose questions wake you.

    The answer counts as the person's own, so read the whole question first and approve only what they would. It
    needs no approval, also in an automatic turn. It answers that question only: one that was answered or withdrawn
    meanwhile is refused. A dangerous command, or reading what may hold secrets, only the person can allow: decline it, or
    pass it up, which takes it straight to them. A question that's passed up stays open in the worker's own pane, and in
    list_sessions.
    """
    from modulus.core import protocol, reports
    from modulus.core.resources.human import pick
    from modulus.core.resources.notify import current_notifier
    from modulus.core.session_bus import AttachConnection, current_session_context

    me = str((current_session_context() or {}).get("session_id") or "")
    wanted, asked_id = (session or "").strip(), (question_id or "").strip()
    report = next((r for r in reports.pending(me) if r.standing and r.id == asked_id), None) if me else None
    if report is None:
        if (why := _why_withdrawn(wanted, asked_id, me)) is not None:
            return f"Error: question {asked_id} was withdrawn by its session: {why}. Nothing was answered."
        return (f"Error: no question {asked_id!r} waits for this session: it was answered or withdrawn, or its session "
                "doesn't report to this one. Nothing was answered.")
    if not wanted or not (report.worker.startswith(wanted) or
                          str((_find_session(wanted)[0] or {}).get("session_id") or "") == report.worker):
        return f"Error: question {asked_id} is from session {report.worker}, not {wanted!r}. Nothing was answered."
    if report.kind != protocol.QUESTION:
        return (f"Error: {asked_id} can't be answered: {protocol.unknown('report', report.kind)}. Session "
                f"{report.worker} speaks protocol {report.protocol}. Nothing was answered.")
    short = report.worker[:8]
    person_only = bool(report.data.get("person_only"))
    if pass_up:
        up = "" if person_only else _next_up(report, me)
        if up:
            if not reports.pass_up(me, asked_id, up):
                return f"Question {asked_id} was answered or withdrawn meanwhile: there's nothing to pass up."
            return (f"Passed question {asked_id} up to session {up[:8]}, which this one reports to. Its answer goes straight "
                    f"to session {short}, and you read it with the next message that wakes you.")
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
            if (person_only or asked.get("person_only")) and picked.lower().startswith("yes"):
                return (f"Error: only the person can say yes to question {asked_id} (a dangerous command, or what may "
                        "hold secrets). It's still open: answer no, or use pass_up=true.")
            accepted = connection.answer_and_wait(asked_id, picked)
    except OSError as exc:
        return f"Error: session {short} didn't confirm the answer: {exc}. list_sessions shows whether it's still open."
    finally:
        connection.close()
    reports.close(me, asked_id)
    if not accepted:
        why = (connection.snapshot.get("withdrawn") or {}).get(asked_id)
        return (f"Not accepted: question {asked_id} was withdrawn by its session: {why}." if why is not None else
                f"Not accepted: question {asked_id} was answered by someone else first, or withdrawn.")
    return f"Answered question {asked_id} of session {short}: {picked}"


def _next_up(report, me: str) -> str:
    """The session a question goes to from this one, or "" for the person."""
    from modulus.core import protocol, reports

    if f"report.{protocol.ANSWER}" not in report.capabilities:
        # It was asked by a session on 0.59 or earlier, which wouldn't see to it that its question goes on when a
        # session that has it closes, or leaves every mailbox once it's answered
        return ""
    above = [one for one in reports.chain_above(me) if one not in (me, report.worker, *reports.passed(report))]
    return above[0] if above else ""


def _why_withdrawn(session: str, question_id: str, me: str) -> str | None:
    """Why a session below this one took back a question, or None when it isn't known to have."""
    from modulus.core.reports import chain_above
    from modulus.core.session_bus import AttachConnection

    worker = _find_session(session)[0] if session and me else None
    if worker is None or me not in chain_above(str(worker.get("session_id") or "")):
        return None
    try:
        connection = AttachConnection(str(worker["session_id"]), interactive=False)
    except OSError:
        return None
    connection.close()
    return (connection.snapshot.get("withdrawn") or {}).get(question_id)


def watch_session(
    session: Annotated[str, "Session ID or unique short ID prefix from list_sessions"],
) -> str:
    """Wake this task when another live session finishes a request, asks a question, or closes.

    The fallback for a session that doesn't report to this one (list_sessions shows which do): the questions of a
    session that reports here, and how its requests end, arrive by themselves, and watching it only adds its closing.
    Use it instead of timers: call it once per session, then end your reply. It keeps watching until the session
    closes, following its pane through /new, and tells you when it ends; /watchers lists it and can cancel it.
    """
    from modulus.core.resources.inbox import require_inbox
    from modulus.core.resources.runtime.terminal.activity import background_text
    from modulus.core.resources.runtime.terminal.outcomes import merge_line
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

    meta = {"session": target_sid}

    def cancel() -> None:
        stopped.set()
        current["connection"].close()
        # Refused after /new and when the chat closes: the conversation that relied on the watch is over
        inbox.deliver(f"[automatic] your watch on session {meta['session'][:8]} was stopped: it no longer wakes you",
                      generation)
    with _adding_watch:
        same = next((m for m in inbox.monitors()
                     if m.live and m.kind == "session" and m.watches.get("session") == target_sid), None)
        if same is not None:
            connection.close()
            return (f"Already watching session {short} ({same.id}): that watch goes on, and no second one was added. "
                    "End your reply now.")
        try:
            watch, generation = inbox.register(cancel, kind="session", meta=meta,
                                               label=lambda: f"session {meta['session'][:8]}: finishes, asks or closes")
        except ValueError:
            connection.close()
            raise
    # A worker's own chat gives this session its questions and how its requests end (modulus/core/reports.py): neither
    # is told a second time from here
    reports = {"here": bool(me) and connection.snapshot.get("reports_to") == me}
    open_now = _listed(connection.snapshot)
    asked = {str(q.get("id")) for q in open_now}
    # The wake-ups for questions, by the question's id: one that's answered before the task got to it is taken back
    told_of: dict[str, str] = {}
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
        head = f"task #{message.get('task')} finished ({message.get('status')}{f' {left}' if left else ''})"
        if reports["here"]:
            watch.event(head)
            return
        merged = merge_line(message)
        wake(head + (f": {said[:600]}" if said else "") + (f"\n{merged}" if merged else ""))

    def asks(question: dict) -> None:
        qid = str(question.get("id") or "")
        if not qid or qid in asked or stopped.is_set():
            return
        asked.add(qid)
        watch.event(f"asks ({question.get('kind') or 'question'} {qid}): "
                    f"{question.get('summary') or question.get('question') or ''}")
        if reports["here"]:
            return
        text = f"[automatic] session {target_sid[:8]} {_question_text(target_sid, question)}"
        told_of[qid] = text
        inbox.deliver(text, generation)

    def settled(qid: str) -> None:
        text = told_of.pop(qid, None)
        if text is not None:
            inbox.withdraw(text)

    def catch_up(snapshot: dict) -> None:
        """What happened while the watch wasn't attached: a short request can end in that time, and a question start."""
        reports["here"] = bool(me) and snapshot.get("reports_to") == me
        pending = _listed(snapshot)
        for qid in set(told_of) - {str(q.get("id")) for q in pending}:
            settled(qid)
        for done in snapshot.get("finished") or []:
            finished(done)
        for question in pending:
            asks(question)

    def reattach(sid: str) -> bool:
        for wait in REATTACH_AFTER:
            try:
                current["connection"] = AttachConnection(sid, interactive=False)
            except OSError:
                if stopped.wait(wait):
                    return False
                continue
            if stopped.is_set():
                # Cancelled meanwhile, which closed the connection before this one
                current["connection"].close()
                return False
            return True
        return False

    def follow() -> None:
        nonlocal target_sid
        ended = ""
        try:
            while not stopped.is_set():
                ended = _follow(current["connection"])
                current["connection"].close()
                if "session ended" in ended:
                    # In 0.62 and earlier, /new starts a new session in the same pane: keep following the worker there
                    after = _in_pane(target, other_than=target_sid, mine=me) if followed else None
                    if after is None:
                        break
                    target_sid = meta["session"] = str(after.get("session_id") or "")
                    ended = "its new conversation couldn't be reached"
                elif stopped.wait(REATTACH_AFTER[0]):
                    break
                if not reattach(target_sid):
                    break
                catch_up(current["connection"].snapshot)
            if not stopped.is_set():
                if "session ended" in ended:
                    wake("closed, so your watch on it has ended")
                    watch.end("its session closed")
                else:
                    wake(f"can't be reached any more ({ended}), so your watch on it has ended: watch it again if you "
                         "still need to, once list_sessions shows it")
                    watch.end(f"it lost the session ({ended})")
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
            elif kind == "question":
                asks(message)
            elif kind == "question_answered":
                settled(str(message.get("id") or ""))
        return "the connection was lost"
    threading.Thread(target=follow, name=f"watch-session-{short}", daemon=True).start()
    if reports["here"]:
        said = (f"Watching session {short}, which reports to this one: its questions and how its requests end arrive by "
                "themselves, once, with or without this watch, which only tells you when it closes.")
        open_now = []
    else:
        said = f"Watching session {short}: you'll be woken when it finishes a request, asks something, or closes."
    waiting = "".join(f"\n\nAlready waiting for an answer: it {_question_text(target_sid, q)}" for q in open_now)
    return f"{said}{waiting}\n\nEnd your reply now." if waiting else f"{said} End your reply now."


def _listed(snapshot: dict) -> list[dict]:
    """The questions a session's snapshot lists as waiting for an answer."""
    return [q for q in snapshot.get("questions") or [] if isinstance(q, dict) and q.get("id")]


def _question_text(session_id: str, question: dict) -> str:
    """A session's question in full, with what it takes to answer it: whoever approves has to see all of it."""
    qid = question.get("id")
    parts = [str(question.get("question") or question.get("summary") or ""),
             *(str(one) for one in question.get("batch") or [])]
    if question.get("destructive"):
        parts.append(f"Careful: {question.get('danger') or 'it deletes, kills or overwrites something'}")
    if question.get("choices"):
        parts.append("Choices: " + " | ".join(str(choice) for choice in question["choices"]))
    parts.append(f"(answer with `modulus answer {session_id[:8]} {qid} \"...\"`)")
    return f"asks ({question.get('kind') or 'question'} {qid}): " + "\n\n".join(part for part in parts if part)
