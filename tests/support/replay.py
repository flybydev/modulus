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
from tests.support.fakes import ScriptedLLM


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


def hydrate_placeholders(
    value: Any,
    *,
    workspace: Path | str | None = None,
    repo: Path | str | None = None,
    home: Path | str | None = None,
) -> Any:
    """Replace portable `<worktree>`, `<repo>`, and `<home>` placeholders with temporary test paths."""
    ws_str = str(workspace) if workspace is not None else None
    repo_str = str(repo) if repo is not None else ws_str
    home_str = str(home) if home is not None else ws_str

    def _walk(item: Any) -> Any:
        if isinstance(item, str):
            out = item
            if ws_str is not None:
                out = out.replace("<worktree>", ws_str)
            if repo_str is not None:
                out = out.replace("<repo>", repo_str)
            if home_str is not None:
                out = out.replace("<home>", home_str)
            return out
        if isinstance(item, list):
            return [_walk(x) for x in item]
        if isinstance(item, dict):
            return {k: _walk(v) for k, v in item.items()}
        return item

    return _walk(value)


def load_run_record(record_path: Path | str) -> dict[str, Any]:
    """Load a saved or exported run record JSON file."""
    return json.loads(Path(record_path).read_text(encoding="utf-8"))


def scripted_from_run(
    record_path: Path | str,
    *,
    workspace: Path | str | None = None,
    repo: Path | str | None = None,
    home: Path | str | None = None,
) -> dict[str, ScriptedLLM]:
    """
    Build one `ScriptedLLM` per agent name from a saved run record so a flow or deployment can
    replay the recorded conversation offline.
    """
    data = load_run_record(record_path)
    if workspace is not None or repo is not None or home is not None:
        data = hydrate_placeholders(data, workspace=workspace, repo=repo, home=home)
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
