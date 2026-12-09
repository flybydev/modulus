# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Offline replay harness: build `ScriptedLLM` instances from a saved run record so a flow or
deployment can replay the same conversation offline against a temporary workspace.
"""

import json
from pathlib import Path
from typing import Any

from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from tests.fakes import ScriptedLLM


def _responses_from_entry(entry: dict[str, Any]) -> list[LLMResponse]:
    """Reconstruct ordered LLMResponses for a single agent step or sub-agent trace entry."""
    turns = entry.get("turns") or []
    tool_calls = entry.get("tool_calls") or []
    output = entry.get("output") or ""
    responses: list[LLMResponse] = []

    if turns:
        for idx, turn in enumerate(turns):
            call_indexes = turn.get("calls") or []
            tcs: list[ToolCall] = []
            for n, call_idx in enumerate(call_indexes):
                if 0 <= call_idx < len(tool_calls):
                    raw = tool_calls[call_idx]
                    tcs.append(ToolCall(
                        id=f"replay_{idx}_{n}",
                        name=str(raw.get("name", "")),
                        arguments=dict(raw.get("arguments") or {}),
                    ))
            if tcs:
                responses.append(LLMResponse(
                    text=str(turn.get("text") or ""),
                    tool_calls=tcs,
                    stop_reason="tool_use",
                ))
            else:
                text = str(turn.get("text") or "")
                if not text and idx == len(turns) - 1:
                    text = str(output)
                responses.append(LLMResponse(text=text, stop_reason="end_turn"))
    elif output or tool_calls:
        if tool_calls:
            tcs = [
                ToolCall(id=f"replay_0_{n}", name=str(raw.get("name", "")), arguments=dict(raw.get("arguments") or {}))
                for n, raw in enumerate(tool_calls)
            ]
            responses.append(LLMResponse(text="", tool_calls=tcs, stop_reason="tool_use"))
        responses.append(LLMResponse(text=str(output), stop_reason="end_turn"))

    return responses


def _collect_agent_responses(steps: list[dict[str, Any]], by_agent: dict[str, list[LLMResponse]]) -> None:
    """Walk flow trace steps (including nested subflow traces and sub-agent calls) in order."""
    for step in steps:
        agent_name = step.get("agent")
        if agent_name:
            by_agent.setdefault(agent_name, []).extend(_responses_from_entry(step))
        for sub in step.get("subagents") or []:
            sub_agent = sub.get("agent")
            if sub_agent:
                by_agent.setdefault(sub_agent, []).extend(_responses_from_entry(sub))
            if sub.get("subagents"):
                _collect_agent_responses(sub["subagents"], by_agent)
        if step.get("trace"):
            _collect_agent_responses(step["trace"], by_agent)


def load_run_record(record_path: Path | str) -> dict[str, Any]:
    """Load a saved or exported run record JSON file."""
    return json.loads(Path(record_path).read_text(encoding="utf-8"))


def scripted_from_run(record_path: Path | str) -> dict[str, ScriptedLLM]:
    """
    Build one `ScriptedLLM` per agent name from a saved run record so a flow or deployment can
    replay the recorded conversation offline.
    """
    data = load_run_record(record_path)
    by_agent: dict[str, list[LLMResponse]] = {}

    # Deployment run records store `trace: [{"node": ..., "steps": [...]}, ...]`.
    # Flow-only records may store `steps: [...]` or `flows: {name: {"trace": [...]}}`.
    if isinstance(data.get("trace"), list):
        for item in data["trace"]:
            if isinstance(item, dict) and isinstance(item.get("steps"), list):
                _collect_agent_responses(item["steps"], by_agent)
            elif isinstance(item, dict) and (item.get("step") or item.get("agent")):
                _collect_agent_responses([item], by_agent)
    if isinstance(data.get("steps"), list):
        _collect_agent_responses(data["steps"], by_agent)
    if not by_agent and isinstance(data.get("flows"), dict):
        for flow_state in data["flows"].values():
            if isinstance(flow_state, dict) and isinstance(flow_state.get("trace"), list):
                _collect_agent_responses(flow_state["trace"], by_agent)

    return {name: ScriptedLLM(*responses) for name, responses in by_agent.items()}
