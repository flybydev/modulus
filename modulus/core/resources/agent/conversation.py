# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The messages a model is sent: as they stood when a request was answered, from saved turns, and what must hold of them."""

from dataclasses import dataclass

from modulus.core.invariants import invariant
from modulus.core.resources.agent.request import Request
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.memory import Turn
from modulus.core.resources.tool import PURPOSE


@dataclass
class Conversation:
    """
    An agent's request as it stood when it answered: every message (the request at `start`, earlier
    turns before it), and the system prompt it was sent with. A flow step that goes round a loop with
    keep_context = true carries on from it, rather than starting over from a summary of its last answer.
    """
    messages: list[Message]
    start: int
    system: str | None
    request: Request | None = None    # with what the person added while it worked


def check_tool_call_results(messages: list[Message]) -> None:
    """Verify every assistant tool call has exactly one matching tool result before the next model call."""
    for idx, msg in enumerate(messages):
        if msg.role != "assistant" or not msg.tool_calls:
            continue
        next_msg = messages[idx + 1] if idx + 1 < len(messages) else None
        has_tool_msg = next_msg is not None and next_msg.role == "tool"
        results = (next_msg.tool_results or []) if has_tool_msg and next_msg is not None else []
        ok = (
            has_tool_msg
            and len(results) == len(msg.tool_calls)
            and {r.tool_call_id for r in results} == {c.id for c in msg.tool_calls}
        )
        invariant(
            ok,
            "assistant tool calls do not have exactly one result each before next model call",
            lambda msg=msg, results=results: f"expected={[c.id for c in msg.tool_calls]}, got={[r.tool_call_id for r in results]}",
        )


def rebuild_turns(messages: list[Message]) -> None:
    """
    After earlier messages were edited: send every turn rebuilt from its text and tool calls, not as the
    provider returned it. Claude's thinking blocks are only valid after the exact conversation that
    produced them, so turns that keep them after an edit would be refused.
    """
    for message in messages:
        message.raw = None


def replay_turns(turns: list[Turn]) -> list[Message]:
    """Earlier turns as the messages they were: user, tool calls and their results, reply."""
    messages: list[Message] = []
    for i, turn in enumerate(turns):
        messages.append(Message(role="user", content=turn.user, images=list(turn.images)))
        reply = turn.reply
        if turn.said and not turn.tools:
            reply = f"{turn.said}\n\n{reply}"
        if turn.tools:
            # With their purposes, as the model wrote them: it goes on giving one when its earlier calls have one
            calls = [ToolCall(f"history_{i}_{j}", t["name"],
                              {**t["arguments"], PURPOSE: t["purpose"]} if t.get("purpose") else t["arguments"])
                     for j, t in enumerate(turn.tools)]
            messages.append(Message(role="assistant", content=turn.said, tool_calls=calls))
            messages.append(Message(role="tool", tool_results=[
                ToolResult(call.id, call.name, t["result"], t["is_error"]) for call, t in zip(calls, turn.tools)]))
        messages.append(Message(role="assistant", content=reply, raw=turn.session))
    return messages
