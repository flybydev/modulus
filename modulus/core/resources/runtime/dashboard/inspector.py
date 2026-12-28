# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Deployment/chat inspection and action application for the TUI dashboard."""
from __future__ import annotations

import time
from typing import Any, Protocol

from modulus.core.resources.llm.prices import price_for
from modulus.core.resources.runtime.terminal.formatting import clip as _clip


class DashboardChatProtocol(Protocol):
    """Narrow interface that dashboard reads/updates on TerminalChat."""

    deployment: Any
    spent: dict[str, Any]
    session_limit: float | None
    request_limit: float | None
    session_id: str
    console: Any
    _active_activity: Any
    _input_lock: Any
    tasks: Any
    _selected_task: Any


def _provider_name(agent: Any) -> str:
    llm = getattr(agent, "llm", None)
    if llm is None:
        return "unknown"
    provider = getattr(llm, "provider", None)
    if provider is not None:
        cfg = getattr(provider, "config", None)
        if cfg is not None and getattr(cfg, "type", None):
            return str(cfg.type)
        name = type(provider).__name__
        if name.endswith("Provider"):
            name = name[:-8]
        return name.lower() or "unknown"
    name = type(llm).__name__
    if name.endswith("LLM"):
        name = name[:-3]
    return name.lower() or "unknown"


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


def collect_provider_model_info(chat: DashboardChatProtocol | Any) -> dict[str, Any]:
    """Collect configured providers, models, pricing, and session/live token & cost usage."""
    deployment = getattr(chat, "deployment", None)
    prices_table = getattr(deployment, "prices", None) if deployment is not None else None

    spent = getattr(chat, "spent", None) or {}
    agent_costs: dict[str, float] = dict(spent.get("agents") or {})
    total_cost = float(spent.get("cost") or 0.0)
    total_input = int(spent.get("input") or 0)
    total_output = int(spent.get("output") or 0)
    total_requests = int(spent.get("requests") or 0)

    seen_activities: set[int] = set()

    def _add_activity(act: Any) -> None:
        nonlocal total_cost, total_input, total_output
        if act is None or id(act) in seen_activities:
            return
        seen_activities.add(id(act))
        alock = getattr(act, "lock", None)
        if alock is not None:
            with alock:
                a_cost = float(getattr(act, "cost", 0.0) or 0.0)
                a_in = int(getattr(act, "input_tokens", 0) or 0)
                a_out = int(getattr(act, "output_tokens", 0) or 0)
                a_by_agent = dict(getattr(act, "cost_by_agent", None) or {})
        else:
            a_cost = float(getattr(act, "cost", 0.0) or 0.0)
            a_in = int(getattr(act, "input_tokens", 0) or 0)
            a_out = int(getattr(act, "output_tokens", 0) or 0)
            a_by_agent = dict(getattr(act, "cost_by_agent", None) or {})
        total_cost += a_cost
        total_input += a_in
        total_output += a_out
        for name, c in a_by_agent.items():
            agent_costs[name] = agent_costs.get(name, 0.0) + float(c or 0.0)

    active = getattr(chat, "_active_activity", None)
    _add_activity(active)

    live_activities: list[Any] = []
    lock = getattr(chat, "_input_lock", None)
    tasks_mgr = getattr(chat, "tasks", None)
    if tasks_mgr is not None:
        focused_id = getattr(tasks_mgr, "focused", None)
        if lock is not None:
            with lock:
                task_list = list(getattr(tasks_mgr, "tasks", {}).values())
        else:
            task_list = list(getattr(tasks_mgr, "tasks", {}).values())
        for task in task_list:
            if active is not None and task.id == focused_id:
                continue
            if task.status in ("running", "waiting") and task.activity is not None:
                live_activities.append(task.activity)
    for act in live_activities:
        _add_activity(act)

    rows: list[dict[str, Any]] = []
    seen_agents = set()
    for agent_name, agent in _iter_deployment_agents(deployment):
        seen_agents.add(agent_name)
        provider = _provider_name(agent)
        model = _agent_model(agent)
        llm = getattr(agent, "llm", None)
        params = getattr(llm, "params", None) or {}
        price = price_for(model, params, prices_table)
        rows.append({
            "agent": agent_name,
            "provider": provider,
            "model": model,
            "price": price,
            "subscription": getattr(llm, "subscription", False) is True,
            "cost": agent_costs.get(agent_name, 0.0),
        })

    # Include any agent that incurred cost even if not in top-level flow.agents
    for agent_name, c in agent_costs.items():
        if agent_name not in seen_agents:
            rows.append({
                "agent": agent_name,
                "provider": "—",
                "model": "—",
                "price": None,
                "subscription": False,
                "cost": c,
            })

    return {
        "rows": rows,
        "total_cost": total_cost,
        "total_input": total_input,
        "total_output": total_output,
        "total_requests": total_requests,
        "session_limit": getattr(chat, "session_limit", None),
        "request_limit": getattr(chat, "request_limit", None),
    }


def collect_dashboard_items(chat: DashboardChatProtocol | Any) -> list[dict[str, Any]]:
    """Build the navigable list of active agents/subagents and parallel tasks."""
    items: list[dict[str, Any]] = []
    active = getattr(chat, "_active_activity", None)
    running_agents: list[Any] = []
    if active is not None:
        alock = getattr(active, "lock", None)
        if alock is not None:
            with alock:
                running_agents = list(getattr(active, "running", None) or [])
        else:
            running_agents = list(getattr(active, "running", None) or [])

    # 1. Active agents & subagents
    for idx, state in enumerate(running_agents):
        depth = int(getattr(state, "depth", 0) or 0)
        label = getattr(state, "label", None)
        if label == "":
            continue        # what it runs in, or what runs in it, is shown
        name = label or getattr(state, "name", None) or getattr(state, "step", "agent")
        tool = getattr(state, "tool", None)
        doing = (getattr(state, "purpose", "") or f"running {tool}") if tool else (f"turn {state.turn}" if getattr(state, "turn", 0) else "working")
        snippet = getattr(state, "text", "") or getattr(state, "thinking", "") or doing
        items.append({
            "kind": "agent",
            "id": idx,
            "title": f"{'subagent' if depth > 0 else 'agent'} {name}",
            "status": "running",
            "doing": doing,
            "snippet": _clip(snippet, 120),
            "elapsed": time.monotonic() - getattr(state, "started", time.monotonic()),
            "tokens": int(getattr(state, "output_tokens", 0) or 0),
            "cost": float(getattr(state, "cost", 0.0) or 0.0),
            "depth": depth + 1,
        })

    # 2. Additional tasks (all tasks other than task 1)
    extra_tasks: list[dict[str, Any]] = []
    lock = getattr(chat, "_input_lock", None)
    tasks_mgr = getattr(chat, "tasks", None)
    if tasks_mgr is not None:
        if lock is not None:
            with lock:
                extra_tasks = [row for row in tasks_mgr.snapshot() if row["id"] != 1]
        else:
            extra_tasks = [row for row in tasks_mgr.snapshot() if row["id"] != 1]

    for t in extra_tasks:
        status = t.get("status") or "running"
        doing = t.get("doing") or status
        live_text = (t.get("live_text") or "").strip()
        result = (t.get("result") or "").strip()
        error = (t.get("error") or "").strip()
        events = t.get("events") or []
        if status == "error" and error:
            snippet = error
        elif status == "done" and result:
            snippet = result
        elif live_text:
            snippet = live_text.splitlines()[-1]
        elif events:
            snippet = events[-1]
        else:
            snippet = t.get("prompt") or ""

        items.append({
            "kind": "task",
            "id": t["id"],
            "title": f"task #{t['id']} · {_clip(t.get('prompt') or '', 42)}",
            "status": status,
            "doing": doing,
            "snippet": _clip(snippet, 120),
            "elapsed": float(t.get("elapsed") or 0.0),
            "tokens": int(t.get("output_tokens") or 0),
            "cost": float(t.get("cost") or 0.0),
            "depth": 0,
        })

    return items


def apply_dashboard_action(chat: DashboardChatProtocol | Any, action: dict[str, Any] | None) -> str | None:
    """Apply the selected dashboard action to TerminalChat."""
    if not action or action.get("action") != "open":
        return None
    item = action.get("item") or {}
    kind = item.get("kind")
    if kind == "task":
        tid = item.get("id")
        app = getattr(chat, "_textual_app", None)
        if app is not None and isinstance(tid, int):
            app.focus_task(tid)
            return "task"
        with chat._input_lock:
            tasks_mgr = getattr(chat, "tasks", None)
            if tasks_mgr is not None and isinstance(tid, int):
                tasks_mgr.focus(tid)
            chat._selected_task = tid
        return "task"
    if kind == "agent":
        active = getattr(chat, "_active_activity", None)
        if active is not None:
            with active.lock:
                idx = item.get("id")
                if isinstance(idx, int) and 0 <= idx < len(active.running):
                    chat.tasks.current.show_whole()     # a shell or monitor that's shown would stay
                    active.select(active.running[idx])
        return "agent"
    # Main session (task 1)
    app = getattr(chat, "_textual_app", None)
    if app is not None:
        app.focus_task(1)
    with chat._input_lock:
        tasks_mgr = getattr(chat, "tasks", None)
        if tasks_mgr is not None and app is None:
            tasks_mgr.focus(1)
        chat._selected_task = None
    if tasks_mgr is not None:
        tasks_mgr.current.show_whole()
    return "main"
