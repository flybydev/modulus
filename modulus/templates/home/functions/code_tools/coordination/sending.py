# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools for sending another live local Modulus session a message and taking it back.

A worker (see `sessions.is_own_worker`) gets the message as a request of its own, which may come with a brief: files to
read, files that are its own, and limits on what it may cost. Any other session gets it as a note marked as from this one,
and the person is asked first.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, NamedTuple

from code_tools.approvals.actions import Action
from code_tools.approvals.paths import first_lines
from code_tools.approvals.permissions import ask_rule, permit
from code_tools.coordination.ownership import overlaps
from code_tools.coordination.sessions import find_session, is_own_worker

# The most text a request with files in it may have, in bytes: the message has to fit on the socket
MAX_BRIEF_BYTES = 24 * 1024


def message_action(kind: str, target: str, named: str, where: str, text: str, lasting: bool = True) -> Action:
    """
    The action of sending `text` to another session, for `permit`: `kind` ("session", "claude") and `target` say which
    one a remembered answer covers, `named` is how the person knows it. The person decides, never the classifier: the
    session acts on what it's told, and nothing here shows what that does.
    """
    return Action(
        "message", f"Send a message to {named} in {where}?\n\n{first_lines(text)}", summary=f"send a message to {named}",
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
    from modulus.core.sessions.bus import current_session_context

    query = (session or "").strip()
    if not query:
        return "Error: session ID is required."
    body = (text or "").strip()
    if not body:
        return "Error: message text cannot be empty."
    ctx = current_session_context() or {}
    me = str(ctx.get("session_id") or "")
    target, problem = find_session(query)
    if target is None:
        return problem
    if me and _id(target) == me:
        return f"Error: cannot send a message to this session itself ({me[:8]})."
    if priority not in (None, "now", "next", "idle"):
        return f"Error: priority is now, next or idle, not {priority!r}."
    command = body.startswith(("/", "!"))
    # A request never reaches the agent that's at work, a note from another session does. A command is always a request
    note = priority == "now" and not fresh and not command and _at_work(target, 1 if task is None else task)

    given = _Brief(body, {})
    fields = {name: value for name, value in (("files", files), ("max_cost", max_cost), ("max_minutes", max_minutes)) if value}
    if fields or brief_files:
        if not me or target.get("reports_to") != me:
            return (f"Error: brief_files, files, max_cost and max_minutes are for a worker, and session {_short(target)} "
                    "doesn't report to this one. Nothing was sent.")
        if note or command:
            return ("Error: brief_files, files, max_cost and max_minutes come with a request, not with a note or a command. "
                    "Nothing was sent.")
        try:
            given = _with_brief(body, fields, brief_files or [], target, me)
        except ValueError as exc:
            return f"Error: {exc}"

    opened_here = is_own_worker(target)
    if fresh and not opened_here:
        return "Error: fresh=true is only for a session you started (in a pane you opened with open_terminal)."
    where = str(target.get("folder") or "unknown folder")
    action = message_action("session", _id(target), f"session {_short(target)}", where, body)
    if (not opened_here or ask_rule(action)) and (refused := permit(action)):
        return f"Error: {refused}"
    if opened_here and not note:
        return _send_request(target, 1 if task is None else task, given, fresh, priority, me)
    sender = {"session": me, "task": ctx.get("task_id"), "folder": str(ctx.get("folder") or "")}
    return _send_note(target, task, body, priority, sender, at_next_step=note)


class _Brief(NamedTuple):
    """A request's text with its files, the brief it comes with, and what the reply says about that brief."""
    text: str
    fields: dict[str, Any]
    said: str = ""


def _with_brief(body: str, fields: dict[str, Any], paths: list[str], target: dict, me: str) -> _Brief:
    """A request to a worker with the text of `paths` and the brief in `fields`. Raises when it can't be sent, with why."""
    from modulus.core.sessions import brief
    from modulus.core.sessions.protocol import MESSAGE_BRIEF

    try:
        limits = brief.read(fields)[0]
        body += _with_files(paths)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{exc}. Nothing was sent.") from exc
    said = ""
    if fields and MESSAGE_BRIEF not in (target.get("capabilities") or []):
        body += f"\n\n{limits.as_prose()}\nNothing stops you at them: keep to them yourself."
        what = " and ".join(part for part in ("files" if "files" in fields else "",
                                              "limits" if fields.keys() - {"files"} else "") if part)
        unasked = ", nor asks other workers before they edit its files" if "files" in fields else ""
        said = (f". Its {what} are only in the text, and nothing holds it to them{unasked}: that session "
                "runs an older Modulus, which can't take a brief")
        fields = {}
    elif "files" in fields:
        said = overlaps(list(limits.files), target, me)
    if (size := len(body.encode())) > MAX_BRIEF_BYTES:
        raise ValueError(f"the request has {size:,} bytes with its files, more than the {MAX_BRIEF_BYTES:,} it may have. "
                         "Nothing was sent: send less, or name the files it can read itself.")
    return _Brief(body, fields, said)


def _send_request(target: dict, task: int, given: _Brief, fresh: bool, priority: str | None, me: str) -> str:
    """Send a worker this session started a request, taken as its person's own, as `modulus send` does; returns the reply."""
    from modulus.core.sessions.bus import AttachConnection

    def send(message: str, fields: dict[str, Any] | None = None) -> dict:
        connection = AttachConnection(_id(target))
        try:
            # /new has the priority of the task that follows it, or that could come before it
            return connection.send_and_wait(task, message, priority=priority or "", brief=fields)
        finally:
            connection.close()
    try:
        if fresh:
            send("/new")
        outcome = send(given.text, given.fields)
    except (OSError, TimeoutError) as exc:
        return f"Error: session {_short(target)} didn't confirm the message: {exc}"
    # A reply that came late can find the message over already
    over = {"done": "handled already", "withdrawn": "withdrawn",
            "dropped": f"it won't run: {outcome.get('why') or 'it was dropped'}"}
    how = _when(outcome) if outcome.get("queued") else over.get(str(outcome.get("state")), "started")
    return (f"Sent to session {_short(target)} task #{task} as a request ({how})"
            + (", in a new conversation" if fresh else "") + _kept(outcome) + _ignored(outcome, priority)
            + given.said + _unknown_fields(outcome)
            + (". It reports to this session: how the request ends arrives here by itself."
               if me and target.get("reports_to") == me else
               ". watch_session wakes you when it finishes or asks;"))


def _send_note(target: dict, task: int | None, text: str, priority: str | None, sender: dict[str, Any],
               at_next_step: bool) -> str:
    """Send a session a message marked as from this one, which a running agent may read `at_next_step`; returns the reply."""
    from modulus.core.sessions.bus import send_session_message

    res = send_session_message(_id(target), text, to_task=task, from_info=sender, priority=priority or "")
    if not res.get("ok"):
        return f"Error: {res.get('error', 'failed to deliver message')}"
    how = ""
    if at_next_step:
        # Also to an older session: that's what it does with every message
        others = "what the person queued" if res.get("priority") else "what is queued"
        how = (" (its agent reads it at its next step, as a note from this session. If the running request ends first, it's a "
               f"request of its own, after {others})")
    elif res.get("priority"):
        how = f" ({_when(res) if res.get('queued') or res.get('ahead') else 'it starts now'})"
    return (f"Sent message to session {_short(target)} task #{res.get('task', 1 if task is None else task)}{how}{_kept(res)}"
            f"{'' if at_next_step else _ignored(res, priority)}.")


def withdraw_message(
    session: Annotated[str, "The session it was sent to: its ID or a unique prefix, or the whole ID when it has closed"],
    message_id: Annotated[str, "The message's ID, from send_to_session's reply"],
) -> str:
    """Take back a message this session sent with send_to_session and that still waits, so that it never runs.

    For one that's outdated or went to the wrong session; also when that session has closed. One that has started goes on:
    the reply says so. Needs no approval.
    """
    from modulus.core.sessions import messages
    from modulus.core.sessions.bus import current_session_context
    from modulus.core.sessions.bus import withdraw_message as withdraw

    query, message_id = (session or "").strip(), (message_id or "").strip()
    target, problem = find_session(query)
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


def _id(target: dict) -> str:
    return str(target.get("session_id") or "")


def _short(target: dict) -> str:
    return _id(target)[:8]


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
    from code_tools.editing.files import may_read
    from modulus.core.sessions.brief import FILES_HEAD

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
