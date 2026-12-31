# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
One reply of the model: asked for with the conversation so far, streamed, cut off when the person interrupts, tried again after
an error (see Attempts), and recorded with what it used and cost.
"""

import hashlib
import inspect
import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from modulus.core.resources.agent.conversation import _check_tool_call_results
from modulus.core.resources.agent.deferred import unwrapped
from modulus.core.resources.agent.model_errors import Attempts
from modulus.core.resources.agent.stopping import Stopped
from modulus.core.resources.agent.watchdog import StallError
from modulus.core.resources.human import steer_requested
from modulus.core.resources.llm.messages import LLMResponse, ToolResult, join_system

if TYPE_CHECKING:
    from modulus.core.resources.agent.run import AgentRun

# Warn once a model's request fills this much of its context window
CONTEXT_WARNING = 0.8


class SteerNow(Exception):
    """The person's message cuts off the reply that's being written."""


def reply_to(run: "AgentRun", results: list[ToolResult]) -> LLMResponse | None:
    """
    The model's reply to the messages, the newest of which are these results (if any). None when the person cut it
    off with a message, which is the newest one then. Cut off for nothing (they selected that message, to edit it),
    it's asked the same again.
    """
    agent = run.agent
    interruptible = True
    while True:
        # Each time: a provider that was cut off can start over, and gets the results cut
        run.questions.add(results, agent.llm, agent.tools if agent.depth == 0 and not agent._restate else ())
        try:
            return _call_model(run, interruptible)
        except SteerNow:
            if run.interject():
                return None
            # Taking in clears the request to interrupt. One that's still there mustn't cut off every reply
            interruptible = not steer_requested()


def supported(call: Callable[..., Any], **options: Any) -> dict[str, Any]:
    """The options that `call` takes, without those that are None: a project's own LLM class may know fewer."""
    try:
        known = inspect.signature(call).parameters
    except (TypeError, ValueError):
        return {}
    return {name: value for name, value in options.items() if value is not None and name in known}


def system_for(llm: Any, system: str | None) -> str | None:
    """The system prompt as this model takes it: with the boundary where it caches, else joined."""
    return system if getattr(llm, "caches_system_prefix", False) else join_system(system)


def _call_model(run: "AgentRun", interruptible: bool) -> LLMResponse:
    """One turn: ask the model, then record the reply. Raises SteerNow when the person interrupts and `interruptible`."""
    agent = run.agent
    run.guard.check()
    # `at` (when the call started) and `prompt` (a key of the tools and system prompt it was sent with) let
    # `modulus insights` tell why a call missed the provider's prompt cache: a long gap, or a changed prefix
    turn = {"turn": len(agent.last_turns) + 1, "text": "", "calls": [], "at": round(time.time(), 3),
            "prompt": _prompt_key(run.system, run.tool_specs)}
    agent.last_turns.append(turn)
    run.guard.touch(f"llm turn {turn['turn']}")
    run.emit({"event": "turn", "turn": turn["turn"], "max": run.max_turns})
    started = time.monotonic()
    response, llm = _ask(run, turn, interruptible)
    run.guard.touch("processing")
    run.manages_context = getattr(llm, "manages_context", False)
    _record(run, turn, response, llm, started)
    return response


def _prompt_key(system: str | None, tool_specs: list[Any]) -> str:
    """A short key of what comes before the conversation in a model call: the system prompt and the tools."""
    tools = sorted(json.dumps({"name": t.name, "description": t.description, "parameters": t.parameters},
                              sort_keys=True, default=str) for t in tool_specs or [])
    return hashlib.sha256(json.dumps([system or "", tools]).encode()).hexdigest()[:12]


def _ask(run: "AgentRun", turn: dict[str, Any], interruptible: bool) -> tuple[LLMResponse, Any]:
    """The reply, and the model that gave it: the agent's own or a fallback."""
    agent, guard = run.agent, run.guard
    written: list[str] = []
    deadline = agent._deadline
    options: dict[str, Any] = {}
    if (left := guard.time_left()) is not None:
        options["timeout"] = left

    def on_delta(kind: str, text: str) -> None:
        guard.touch()
        if kind == "text":
            written.append(text)
        guard.check()
        if interruptible and steer_requested():
            raise SteerNow()
        if deadline is not None and time.monotonic() > deadline:
            raise guard.out_of_time()
        if agent.on_event:
            agent.on_event({"event": "delta", "kind": kind, "text": text})

    # Stream when someone is watching (a chat with live progress), could stop the request,
    # or a stall watchdog is tracking token progress: a streamed reply can be cut off between tokens
    if agent.on_event or agent.cancel is not None or guard.watchdog is not None:
        options["on_delta"] = on_delta
    _check_tool_call_results(run.messages)
    attempts = Attempts(run, deadline)
    while True:
        llm = attempts.llm
        written.clear()
        call = options | supported(llm.chat, cancel=guard.cancel, compact_at=agent.compact_at or None)
        try:
            response = guard.run(lambda: llm.chat(run.messages, system=system_for(llm, run.system),
                                                  tools=run.tool_specs or None, **call))
            return response, llm
        except (Stopped, StallError, SteerNow):
            turn["text"] = "".join(written).strip()     # the person saw it
            raise
        except Exception as e:
            run.questions.take_back()
            # Stopping closes the connection under the request, which surfaces as a network error
            if guard.stopped:
                turn["text"] = "".join(written).strip()
                raise Stopped() from e
            if (stall := guard.stall) is not None:
                raise stall from e
            if not attempts.again_after(e):
                raise


def _record(run: "AgentRun", turn: dict[str, Any], response: LLMResponse, llm: Any, started: float) -> None:
    """Record a reply in its turn and the request's budget, and tell the person what they should know about it."""
    agent = run.agent
    model = llm.get_model() if hasattr(llm, "get_model") else None
    if llm is not agent.llm:
        turn["model"] = model
    if response.model and model and response.model != model and not response.model.startswith(model):
        turn["served_by"] = response.model
    if response.compacted is not None:
        turn["compacted"] = response.compacted
        at = f" at {response.compacted / 1000:.0f}k tokens" if response.compacted else ""
        run.warn(f"Claude Code shortened the conversation{at}")
    if response.thinking:
        agent.last_thinking.append(response.thinking)
    response.tool_calls = [unwrapped(call) for call in response.tool_calls]
    agent.last_stop_reason = response.stop_reason
    dollars = agent._record_call_cost(llm, response)
    turn.update(elapsed=round(time.monotonic() - started, 3), input_tokens=response.input_tokens,
                output_tokens=response.output_tokens, cached_input_tokens=response.cached_input_tokens,
                cache_write_tokens=response.cache_write_tokens, cost=dollars)
    # What the model wrote next to its tool calls ("the test fails because..."): its reasoning, for
    # models that don't think out loud. A final answer is the step's output instead.
    if response.tool_calls and response.text.strip():
        turn["text"] = response.text.strip()
    run.emit({"event": "turn_done", "turn": turn["turn"], "max": run.max_turns, "elapsed": turn["elapsed"],
              "model": model,
              "input_tokens": response.input_tokens, "output_tokens": response.output_tokens, "context": run.context,
              "cached_input_tokens": response.cached_input_tokens,
              "cache_write_tokens": response.cache_write_tokens, "cost": dollars,
              "text": turn["text"] or None, "tools": [c.name for c in response.tool_calls]})
    warned = any("of the model's context" in w for w in agent.last_warnings)
    if not warned and run.context and response.input_tokens and response.input_tokens >= CONTEXT_WARNING * run.context:
        run.warn(f"the conversation fills {response.input_tokens * 100 // run.context}% of the model's context "
                 f"({response.input_tokens} of num_ctx = {run.context} tokens): it may lose track of the start")
