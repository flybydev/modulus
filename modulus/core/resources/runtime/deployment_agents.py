# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The agents of a running deployment, and what their models cost: for the terminal chat and the dashboard alike, so it
imports neither of them.
"""
from __future__ import annotations

from typing import Any

from modulus.core.resources.llm.prices import price_for


def _agent_model(agent: Any) -> str:
    llm = getattr(agent, "llm", None)
    if llm is None:
        return "unknown"
    if hasattr(llm, "get_model"):
        try:
            return str(llm.get_model())
        except Exception:
            pass
    return str(getattr(llm, "model", "unknown"))


def _iter_deployment_agents(deployment: Any) -> list[tuple[str, Any]]:
    """Collect all agents across flows, nested subflows, and AgentTool subagents."""
    found: list[tuple[str, Any]] = []
    seen_agents = set()
    seen_flows = set()

    def _visit_agent(name: str, agent: Any) -> None:
        if agent is None or name in seen_agents:
            return
        seen_agents.add(name)
        found.append((name, agent))
        tools = getattr(agent, "tools", None) or ()
        for tool in tools.values() if isinstance(tools, dict) else tools:
            sub_agent = getattr(tool, "agent", None)
            if sub_agent is not None:
                sub_name = getattr(sub_agent, "name", None) or getattr(tool, "name", None) or "subagent"
                _visit_agent(str(sub_name), sub_agent)

    def _visit_flow(flow: Any) -> None:
        if flow is None or id(flow) in seen_flows:
            return
        seen_flows.add(id(flow))
        for agent_name, agent in (getattr(flow, "agents", None) or {}).items():
            _visit_agent(str(agent_name), agent)
        for subflow in (getattr(flow, "subflows", None) or {}).values():
            _visit_flow(subflow)

    for flow in (getattr(deployment, "flows", None) or {}).values():
        _visit_flow(flow)
    return found


def on_subscription(deployment: Any) -> bool:
    """
    Whether a $0 total means a subscription paid: it's known to cover an agent, and every other agent's model has a
    price, so its calls would have shown. An agent with no known price (or a free model) could have made them instead.
    """
    covered = False
    for _, agent in _iter_deployment_agents(deployment):
        llm = getattr(agent, "llm", None)
        if getattr(llm, "subscription", False) is True:
            covered = True
            continue
        price = price_for(_agent_model(agent), getattr(llm, "params", None) or {}, getattr(deployment, "prices", None))
        if not any((price or {}).values()):
            return False
    return covered
