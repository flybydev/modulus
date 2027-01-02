# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What a running tool can ask about its surroundings: which agent called it, and what the person asked for."""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from modulus.core.approvals.scope import persons_words
from modulus.core.context import bound
from modulus.core.resources.llm.messages import Message

if TYPE_CHECKING:
    from modulus.core.resources.agent.agent import Agent

# The agent whose tool is running, so a tool that runs models itself (Flow's try_flow) can spend
# from that agent's budget and report under it
RUNNING_AGENT: contextvars.ContextVar[Agent | None] = contextvars.ContextVar("modulus_running_agent", default=None)


def running_agent() -> Agent | None:
    """The agent whose tool call is running now, if any."""
    return RUNNING_AGENT.get()


@dataclass(frozen=True)
class Request:
    """
    What the person asked, for a tool that judges an action by it (a permission check): their latest message, and
    the (role, text) messages before it. In a sub-agent it's still the person's request, not the task an agent
    wrote for it, so a model can't grant itself permission by how it words a task.

    `session_id` is the conversation it belongs to, for a tool or context function that keeps something per
    conversation (a chat has one for each of its tasks, so the chat's own id doesn't say which).
    """
    text: str
    earlier: tuple[tuple[str, str], ...] = ()
    session_id: str | None = None


CURRENT_REQUEST: contextvars.ContextVar[Request | None] = contextvars.ContextVar("modulus_request", default=None)


def current_request() -> Request | None:
    """The person's request that the running tool call works on, if an agent is running."""
    return CURRENT_REQUEST.get()


@contextmanager
def answering(request: Request, agent: Agent) -> Iterator[None]:
    """
    Run code as a tool call of `agent` would while it works on `request`, without running the agent: an eval of a
    permission check, say. Model calls the code makes are charged to the agent's budget.
    """
    with bound(CURRENT_REQUEST, request), bound(RUNNING_AGENT, agent):
        yield


def what_was_said(messages: list[Message]) -> tuple[tuple[str, str], ...]:
    return tuple((m.role, persons_words(m.content) if m.role == "user" else m.content)
                 for m in messages if m.role in ("user", "assistant") and m.content)


def report_progress(text: str = "", *, agent: Agent | None = None) -> None:
    """Record forward progress from a running tool: touches the agent's watchdog and emits a log event."""
    target = agent if agent is not None else RUNNING_AGENT.get()
    if target is None:
        return
    # The agents waiting on this one are making progress too
    agent = target
    while agent is not None:
        if (watchdog := agent._watchdog) is not None:
            watchdog.touch()
        agent = agent.caller
    if text and target.on_event is not None:
        target.on_event({"event": "log", "text": text})


def report_current_step(text: str | None) -> None:
    """
    Say which step of its own plan the agent is on, from a running tool that keeps one (a todo list): the status
    line shows it until the next report. None or empty: no step is in progress.
    """
    agent = RUNNING_AGENT.get()
    if agent is not None and agent.on_event is not None:
        agent.on_event({"event": "current_step", "text": " ".join((text or "").split())})


def report_plan(items: list[dict[str, Any]], text: str = "") -> None:
    """
    Show the agent's whole plan, from a running tool that keeps one: each item's `text` and `status` ("todo", "doing" or
    "done"), in order, and the `text` of a written plan, in Markdown. Each report takes the place of the one before.
    """
    agent = RUNNING_AGENT.get()
    if agent is not None and agent.on_event is not None:
        agent.on_event({"event": "plan", "items": items, "text": text})
