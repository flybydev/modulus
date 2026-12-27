# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Who handles a message in the `modulus` chat (flows/working.toml). The first agent gets what the person writes, and
hands it on when its call to `escalate` succeeds, so everything that isn't an escalation has to raise. What wakes the
chat by itself goes to whoever is waiting for it (`waiting_for`).
"""

import json
import re
import time
from pathlib import Path
from typing import Annotated, Literal

from code_tools import job, rewind
from modulus.core.resources.inbox import is_automatic
from modulus.core.resources.tool import function

# The step of flows/working.toml whose tool calls decide the escalation
FIRST_STEP = "modulus"
TOOL = "escalate"
CODER, COORDINATOR = "coder", "coordinator"
ESCALATIONS = (CODER, COORDINATOR)
# The person's words that keep a request with the first agent, at the start of their message: "don't just do it
# in one file" further in is an ordinary request
STAY = re.compile(r"^\s*(?:no[,.!\s]+)?just do it\b|^\s*@here\b", re.IGNORECASE)
ANNOUNCED_CHARS = 200
FOUND_CHARS = 3000
# Which conversations escalated, and to whom, in the home project: kept as long as nothing touches it for this long
ESCALATED = Path(".modulus") / "escalated"
KEPT_SECONDS = 30 * 24 * 3600
# Only the coder's lead agent starts tasks and background helpers
_CODERS = ("[agent-started", "[automatic] helper ")
# Messages from and about other sessions, which only an agent with the session tools can act on
_SESSIONS = re.compile(r"^\[from session |^\[automatic\] session |^\[automatic\] [^\n]*\bsessions that report to this one")


@function("Hand this request to someone better placed, who answers the person instead of you. to=\"coder\": for a "
          "larger change (several files, a design decision, a bug whose cause isn't clear): it works in its own git "
          "worktree, runs the tests, has the change reviewed and merges it. "
          "to=\"coordinator\": on the strongest model, for a big job (several changes, or several "
          "agents at once): it plans, opens other sessions for the parts, follows them and reports. Call it once, "
          "then end your turn with a short note of what you found. It fails when the person said to just do it.")
def escalate(to: Annotated[Literal["coder", "coordinator"], "Who takes the request over"],
             task: Annotated[str, "The whole task for them, who haven't read what you read: what to do, where, and "
                                  "what you found"]) -> str:
    from modulus.core.resources.agent import current_request

    if to not in ESCALATIONS:
        raise ValueError(f"escalate to one of: {', '.join(ESCALATIONS)}")
    task = (task or "").strip()
    if not task:
        raise ValueError("say what to hand over")
    request = current_request()
    if request is not None and STAY.search(request.text):
        raise ValueError("not escalated: the person asked you to do this yourself (\"just do it\"). Do it here, as "
                         "well as your tools allow, and say what you left out")
    return f"escalating to {to}: {task}"


def _record(ctx) -> Path | None:
    session = re.sub(r"[^\w.-]", "_", str(getattr(ctx, "session_id", None) or ""))
    return Path(ctx.root) / ESCALATED / f"{session}.json" if session else None


def escalated(ctx) -> list[str]:
    """Whom this conversation has escalated to so far."""
    file = _record(ctx)
    try:
        found = json.loads(file.read_text(encoding="utf-8")) if file is not None else []
    except (OSError, ValueError):
        return []
    return [who for who in found if who in ESCALATIONS] if isinstance(found, list) else []


def _remember(ctx, to: str) -> None:
    """Keep on disk that the conversation escalated to `to`, so its wake-ups find it after a restart too."""
    file = _record(ctx)
    if file is None:
        return
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(sorted({*escalated(ctx), to})), encoding="utf-8")
        for old in file.parent.glob("*.json"):
            if time.time() - old.stat().st_mtime > KEPT_SECONDS:
                old.unlink(missing_ok=True)
    except OSError:
        pass    # the request still goes on


def waiting_for(text: str, before: list[str]) -> str | None:
    """
    Who gets a message no person wrote (a wake-up, a worker's report or question, a command that ended), given whom
    the conversation escalated to before: the first agent has none of the tools that set most of these up. None for
    the first agent, which gets the person's messages, and the end of its own commands.
    """
    text = text.lstrip()
    if text.startswith(_CODERS):
        return CODER
    if not is_automatic(text):
        return None
    # A coordinator's job outlasts the requests between its wake-ups, also one that went to the coder
    for who in (COORDINATOR, CODER):
        if who in before:
            return who
    return COORDINATOR if _SESSIONS.match(text) else None


def start_request(text: str, ctx) -> str:
    """
    Before anyone works: a new request starts, so /undo puts back what this one changes. Nothing for the first
    agent, or JSON {"to", "task"} for a message that goes straight to someone else.
    """
    rewind.begin_request(time.time(), getattr(ctx, "session_id", None))
    to = waiting_for(text, escalated(ctx))
    if to is None:
        return ""
    _remember(ctx, to)
    # The coordinator is an agent of this flow, so it's given the message anyway
    return json.dumps({"to": to, "task": text if to == CODER else ""})


def hand_off(text: str, ctx) -> str:
    """
    After an escalation: announce it in one line, and write the request for whoever takes over, from the task the
    first agent gave and what it found. JSON {"to", "task"}. For the coder the task starts with @task, so its lead
    agent takes it. Of several escalations in one request, the last one counts.
    """
    calls = [call for call in ctx.tool_calls.get(FIRST_STEP, []) if call["name"] == TOOL and not call["is_error"]]
    if not calls:
        raise ValueError("nothing was escalated")
    # From the call's result ("escalating to <who>: <task>")
    head, _, task = calls[-1]["result"].partition(": ")
    to = head.rpartition(" ")[2]
    if to not in ESCALATIONS:
        raise ValueError(f"can't read who it was escalated to: {head!r}")
    _remember(ctx, to)
    if to == COORDINATOR:
        job.begin(ctx, task)
    line = " ".join(task.split())
    if len(line) > ANNOUNCED_CHARS:
        line = line[:ANNOUNCED_CHARS - 1].rstrip() + "…"
    ctx.notice(f"Escalating to the {to}: {line} (stop and say \"no, just do it\" to keep it here)")
    parts = [f"@task {task}" if to == CODER else f"Coordinate this job: {task}"]
    request = (getattr(ctx, "request", "") or "").strip()
    if request and to == CODER:
        parts.append(f"## The person's request, as they wrote it\n\n{request}")
    found = (ctx.outputs.get(FIRST_STEP) or "").strip()
    if found:
        parts.append(f"## What was found before handing it over\n\n{found[:FOUND_CHARS]}")
    return json.dumps({"to": to, "task": "\n\n".join(parts)})
