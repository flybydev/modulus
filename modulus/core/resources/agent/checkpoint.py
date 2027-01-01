# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What an agent's request saves after each round of tool calls (into the runs.Checkpoint of its flow step), and carrying on from
it: a request that was stopped, crashed or waits for an answer goes on at the round it reached.
"""

import uuid
from typing import TYPE_CHECKING, Any

from modulus.core.resources.agent.conversation import rebuild_turns
from modulus.core.resources.agent.records import ToolCallRecord
from modulus.core.resources.agent.request import CURRENT_REQUEST
from modulus.core.resources.llm.messages import Message, message_from_dict, message_to_dict

if TYPE_CHECKING:
    from modulus.core.resources.agent.agent import Agent

# Tells a retry in this process (the flow budget already holds the spending) from a resume in a new one
_PROCESS = uuid.uuid4().hex


def _provider_key(agent: "Agent") -> str:
    return type(agent.llm).__module__


def save_checkpoint(agent: "Agent", messages: list[Message], start: int, system: str | None,
                    pending_wait: dict[str, Any] | None = None) -> None:
    """Save the request as it is now. `pending_wait` is the tool call that waits for an answer, with the rest of its round."""
    if agent._checkpoint is None:
        return
    state: dict[str, Any] = {
        "done": False, "process": _PROCESS, "input": agent._original_input, "provider": _provider_key(agent), "start": start,
        "system": system, "messages": [message_to_dict(m) for m in messages], "spent": agent.budget.spent,
        "flow_budget": agent.budget.parent.id if agent.budget.parent is not None else None,
        "last_turns": agent.last_turns, "tool_calls": [vars(c) for c in agent.last_tool_calls],
        "thinking": agent.last_thinking,
    }
    request = CURRENT_REQUEST.get()
    if agent.depth == 0 and request is not None:
        state["request"] = {"text": request.text, "earlier": request.earlier}
    if pending_wait is not None:
        state["pending_wait"] = pending_wait
    if agent._restate:
        state["restate"] = agent._restate
    agent._checkpoint.save(state)


def restore(agent: "Agent", saved: dict[str, Any]) -> list[Message]:
    """Put a saved request's spending and records back on its agent, and return its conversation."""
    messages = [message_from_dict(m) for m in saved["messages"]]
    # Thinking blocks only hold for the provider that made them
    if saved.get("provider") != _provider_key(agent):
        rebuild_turns(messages)
    spent = saved.get("spent", 0.0)
    if spent:
        parent = agent.budget.parent
        if (saved.get("process") == _PROCESS and saved.get("flow_budget") is not None
                and parent is not None and saved.get("flow_budget") == parent.id):
            # A retry in the same flow.run(): the chain above was charged live for these rounds
            agent.budget.spent = spent
        else:
            # A resumed run (same or new process): this flow.run()'s budget started at 0
            agent.budget.carry(spent)
    agent.last_turns = list(saved.get("last_turns", []))
    agent.last_tool_calls = [ToolCallRecord(**c) for c in saved.get("tool_calls", [])]
    agent.last_thinking = list(saved.get("thinking", []))
    agent._restate = saved.get("restate", "")
    return messages
