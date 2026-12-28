# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
Who handles a message in the `modulus` chat (flows/working.toml). `waiting_for` has the rules, for the person's messages
and for what wakes the chat by itself, and the status line asks it too (`listening`). By default the first agent gets
what the person writes, and hands it on when its call to `escalate` succeeds, so everything that isn't an escalation
has to raise.

What the rules go by is kept per conversation (`_Kept`). A request counts as unfinished from when the coder or the
coordinator gets it, and `request_ended`, the step after them, settles it: one that's stopped, fails or is cut off by a
crash never gets there, so it stays unfinished without anyone noting it, also after a restart.
"""

import json
import os
import re
import time
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

from code_tools import job, rewind
from code_tools.git_flow import EARLIER_REQUEST, NOTHING_CHANGED
from code_tools.last_change import _clip
from modulus.core.resources.human import ends_with_question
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
# And those that send it there whatever else is going on, but not a path like @modulus/cli/main.py
TO_FIRST = re.compile(r"^\s*@modulus(?!\.?[\w/-])", re.IGNORECASE)
ANNOUNCED_CHARS = 200
FOUND_CHARS = 8000
CARRIED_CHARS = 3000
# What's kept of each conversation (_Kept), in the home project: until nothing has touched it for this long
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


@dataclass
class _Kept:
    # Whom the conversation escalated to so far
    escalated: set[str] = field(default_factory=set)
    # Whose last request isn't finished: {"task": what it was, "owed": the person hasn't written since an earlier one
    # that didn't finish, so finishing this one, which no person asked for, doesn't settle that}
    unfinished: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Who the person was last told has the conversation, "" for the first agent: they're told once. And whether that was
    # for a job with workers
    told: str = ""
    told_job: bool = False


def _file(session_id: str | None, root: Path) -> Path | None:
    session = re.sub(r"[^\w.-]", "_", str(session_id or ""))
    return Path(root) / ESCALATED / f"{session}.json" if session else None


def _kept(session_id: str | None, root: Path) -> _Kept:
    file = _file(session_id, root)
    try:
        found = json.loads(file.read_text(encoding="utf-8")) if file is not None else {}
    except (OSError, ValueError):
        return _Kept()
    if isinstance(found, list):     # only the names, before 0.58
        found = {"escalated": found}
    if not isinstance(found, dict):
        return _Kept()
    unfinished: Any = found.get("unfinished") or {}
    return _Kept({who for who in found.get("escalated") or [] if who in ESCALATIONS},
                 {who: entry for who, entry in unfinished.items() if who in ESCALATIONS and isinstance(entry, dict)},
                 str(found.get("told") or ""), bool(found.get("told_job")))


def _keep(ctx, kept: _Kept) -> None:
    file = _file(getattr(ctx, "session_id", None), ctx.root)
    if file is None:
        return
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        # Replaced whole: the status line reads it meanwhile
        new = file.with_suffix(".tmp")
        new.write_text(json.dumps({"escalated": sorted(kept.escalated), "unfinished": kept.unfinished,
                                   **({"told": kept.told, "told_job": kept.told_job} if kept.told else {})}), encoding="utf-8")
        os.replace(new, file)
        for old in file.parent.glob("*.json"):
            if time.time() - old.stat().st_mtime > KEPT_SECONDS:
                old.unlink(missing_ok=True)
    except OSError:
        pass    # the request still goes on


def _remember(ctx, to: str, task: str = "") -> None:
    """Keep on disk that `to` has a request now, so the messages after it find them, after a restart too."""
    kept = _kept(getattr(ctx, "session_id", None), ctx.root)
    earlier = kept.unfinished.get(to)
    kept.escalated.add(to)
    kept.unfinished[to] = {"task": (earlier or {}).get("task") or task, "owed": earlier is not None}
    _keep(ctx, kept)


def _job_open(session_id: str | None, escalated: Collection[str]) -> bool:
    """
    Whether the coordinator's job is open: workers report to this task of the chat, or have reports waiting. After an
    escalation to it, also while a pane it opened may still be starting its worker.
    """
    from modulus.core import reports
    from modulus.core.session_bus import current_session_context

    chat = current_session_context() or {}
    try:
        return reports.job_open(str(chat.get("session_id") or session_id or ""), int(chat.get("task_id") or 1),
                                starting=COORDINATOR in escalated)
    except (OSError, ValueError):
        return False


def waiting_for(text: str, before: Collection[str], unfinished: Collection[str] = (), job_open: bool = False) -> str | None:
    """
    Who gets a message, None for the first agent. Every rule is here: `before` is whom the conversation escalated to,
    `unfinished` whose last request didn't finish, and `job_open` whether the coordinator has workers or reports.

    A person's message goes to whoever left something unfinished (the coder first: it's the more specific), then to
    the coordinator while its job is open, unless it starts with words that keep it with the first agent. A message no
    person wrote (a wake-up, a worker's report or question, a command that ended) goes to who set it up: the first
    agent has none of the tools for most of these, and gets only the end of its own commands.
    """
    text = text.lstrip()
    if text.startswith(_CODERS):
        return CODER
    if not is_automatic(text):
        if STAY.search(text) or TO_FIRST.search(text):
            return None
        for who in ESCALATIONS:
            if who in unfinished:
                return who
        return COORDINATOR if job_open else None
    # A coordinator's job outlasts the requests between its wake-ups, also one that went to the coder
    for who in (COORDINATOR, CODER):
        if who in before:
            return who
    return COORDINATOR if _SESSIONS.match(text) else None


def _shown(ctx, step: str) -> str:
    """The name the person sees for a step of the flow: its or its agent's `title`, else its own."""
    return (getattr(ctx, "titles", None) or {}).get(step) or step


def _tell(ctx, kept: _Kept, to: str | None, text: str, job_open: bool) -> None:
    """Tell the person, once, that their messages go to someone else now, or no longer do."""
    if to is None:
        if not kept.told or (kept.told_job and (STAY.search(text) or TO_FIRST.search(text))):
            return      # one they sent to the first agent themselves changes nothing about an open job
        if not (STAY.search(text) or TO_FIRST.search(text)):
            first, told = _shown(ctx, FIRST_STEP), _shown(ctx, kept.told)
            ctx.notice(f"{first} answers again: the {told}'s job is done." if kept.told_job else
                       f"{first} answers again instead of the {told}.")
    elif to != kept.told:
        why = "because its last request isn't finished" if to in kept.unfinished else "while its workers run"
        ctx.notice(f"The {_shown(ctx, to)} answers {why}. Start a message with @modulus to ask "
                   f"{_shown(ctx, FIRST_STEP)} instead.")
    kept.told, kept.told_job = to or "", to == COORDINATOR and job_open
    _keep(ctx, kept)


def start_request(text: str, ctx) -> str:
    """
    Before anyone works: a new request starts, so /undo puts back what this one changes. Nothing for the first
    agent, or JSON {"to", "task"} for a message that goes straight to someone else.
    """
    session = getattr(ctx, "session_id", None)
    rewind.begin_request(time.time(), session)
    kept = _kept(session, ctx.root)
    person = not is_automatic(text) and not text.lstrip().startswith(_CODERS)
    job_open = person and _job_open(session, kept.escalated)
    to = waiting_for(text, kept.escalated, kept.unfinished, job_open)
    carried = str(kept.unfinished.get(to, {}).get("task") or "") if person and to else ""
    if person:
        _tell(ctx, kept, to, text, job_open)
    if person and kept.unfinished:
        # Something unfinished gets one message of the person's: this was it, whoever they sent it to
        kept.unfinished = {}
        _keep(ctx, kept)
    if to is None:
        return ""
    _remember(ctx, to, f"{_clip(carried, CARRIED_CHARS)}\n\nThen the person wrote: {_clip(text, CARRIED_CHARS)}"
              if carried else text)
    # The conversation has what was said in a stopped request, not the task as it was handed over
    note = f"{EARLIER_REQUEST}\n\n{carried}" if carried else ""
    if to == COORDINATOR:       # an agent of this flow, so it's given the message anyway
        if person:
            job.begin(ctx, replace=False)
        return json.dumps({"to": to, "task": note})
    # Its triage picks the agent, as in the coding chat: a question about the work mustn't get it merged half done
    return json.dumps({"to": to, "task": "\n\n".join(part for part in (text, note) if part)})


def request_ended(text: str, ctx) -> str:
    """
    After the coder or the coordinator answered: whether that finished the request, or the person's next message is
    theirs too. Passes the answer on as it is.
    """
    who = ctx.inputs[-1][0]
    kept = _kept(getattr(ctx, "session_id", None), ctx.root)
    entry = kept.unfinished.get(who)
    if entry is None:
        return text
    if who == CODER:
        steps = next((step.get("trace") or [] for step in reversed(ctx.trace) if step.get("step") == who), [])
        left, merged = _coder_left(steps)
    else:
        left, merged = ends_with_question(text), False
    if left or (entry.get("owed") and not merged):
        entry["owed"] = False
    else:
        del kept.unfinished[who]
    _keep(ctx, kept)
    return text


def _coder_left(steps: list[dict[str, Any]]) -> tuple[bool, bool]:
    """
    From the steps of the coding flow (flows/coding.toml): whether its request ended unfinished, and whether its work
    was merged. Unfinished is work left on its branch (the merge failed, or the person kept it there), giving up, or
    ending with a question. Merged work is finished, whatever the answer asks after it.
    """
    facts: dict[str, Any] = {}
    gave_up, answer = False, ""
    for step in steps:
        said = str(step.get("output") or "")
        if step.get("step") in ("ask", "quick", "lead"):
            answer = said
            continue
        try:
            data = json.loads(said)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("merge"), dict):
            facts = data["merge"]
        elif isinstance(data, dict) and data.get("verdict") == "stopped":     # give_up
            gave_up = True
    if facts.get("merged"):
        return False, True
    # An answer that changed nothing also names the branch, when an earlier request's work is still on it
    on_branch = bool(facts.get("branch")) and not str(facts.get("why_not_merged") or "").startswith(NOTHING_CHANGED)
    return gave_up or on_branch or ends_with_question(answer), False


def listening(session_id: str, running: bool = False) -> str:
    """
    Who gets the person's next message, for the chat's status line: "" for the first agent. While a request runs, how
    it ends isn't known yet, so only an open job counts.
    """
    kept = _kept(session_id, Path("."))
    return waiting_for("", kept.escalated, () if running else kept.unfinished, _job_open(session_id, kept.escalated)) or ""


def job_left(session_id: str) -> str:
    """
    What is left of the coordinator's job when none of its workers is at it, for the session this chat reports to: ""
    once the job is finished.
    """
    unfinished = COORDINATOR in _kept(session_id, Path(".")).unfinished
    parts = sum(not str(item).startswith("[x]") for item in job._read(job._file(session_id))["plan"])
    said = [f"{parts} item{'' if parts == 1 else 's'} of its plan not done"] if parts else []
    if unfinished:
        said.append("its last request didn't finish, or ended with a question")
    return "; ".join(said)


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
    _remember(ctx, to, task)
    if to == COORDINATOR:
        job.begin(ctx, task)
    line = " ".join(task.split())
    if len(line) > ANNOUNCED_CHARS:
        line = line[:ANNOUNCED_CHARS - 1].rstrip() + "…"
    end = "" if line.endswith((".", "!", "?", "…")) else "."
    ctx.notice(f"The {_shown(ctx, to)} takes this over: {line}{end} To keep it here, stop it and say \"just do it\".")
    parts = [f"@task {task}" if to == CODER else f"Coordinate this job: {task}"]
    request = (getattr(ctx, "request", "") or "").strip()
    if request and to == CODER:
        parts.append(f"## The person's request, as they wrote it\n\n{request}")
    found = (ctx.outputs.get(FIRST_STEP) or "").strip()
    if found:
        parts.append(f"## What was found before handing it over\n\n{_clip(found, FOUND_CHARS)}")
    return json.dumps({"to": to, "task": "\n\n".join(parts)})
