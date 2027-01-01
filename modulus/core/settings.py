# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Settings changed for this session from the chat: `/set`, `/effort`, `/compact 2m`, `/turns 40` and the like.

They sit on top of the files and last until the chat ends (/restart and /update hand them to the chat they start,
see `snapshot`); nothing is written to modulus.toml. Two kinds:

- [vars] values (`REVIEW_LINES`, `SANDBOX`, `EFFORT_MID`, ...). Tools that read a var when they run (the code
  agent's do, through `code_tools.state.project_var`) see a change at once, mid-request too. Values used to build agents
  (an LLM's `effort = "@var:EFFORT_MID"`) take effect when the flow is rebuilt, which the chat does at once, for
  the next request.
- Agent settings (`compact_at`, `max_tool_iterations`, `stall_timeout`, ...), for every agent or for one
  (`code.max_tool_iterations`). They take effect when the flow is rebuilt.

One chat runs per process, so the store is process-wide.
"""

import re
import threading
from typing import Any

_lock = threading.Lock()
_vars: dict[str, str] = {}
# "param" applies to every agent, "agent.param" to one (and wins over the first)
_agents: dict[str, Any] = {}

# What /effort sets in every project: the models' effort for each tier and when requests are shortened. A flow adds
# its own (the code agent's chat node: review and tests, see `effort` on terminal.chat). "medium" is the files' own
# values: it clears what the other levels set.
EFFORT_LEVELS: dict[str, dict[str, dict[str, Any]]] = {
    "low": {"vars": {"EFFORT_STRONG": "low", "EFFORT_MID": "low", "EFFORT_CHEAP": "low", "EFFORT_QUICK": "low"},
            "agents": {"compact_at": 40_000}},
    "medium": {"vars": {}, "agents": {}},
    "high": {"vars": {"EFFORT_STRONG": "high", "EFFORT_MID": "medium", "EFFORT_CHEAP": "low", "EFFORT_QUICK": "low"},
             "agents": {"compact_at": 120_000}},
}
# What the last /effort set, so the next one (or medium) clears exactly that
_effort: dict[str, Any] = {"level": None, "vars": [], "agents": []}
_profile: str | None = None


def parse_size(text: str, zero: bool = False) -> int:
    """A token count as people write it: 2000000, 2m, 200k, 1.5M, 60_000, and 0 with `zero`. Raises ValueError otherwise."""
    m = re.fullmatch(r"\s*([0-9][0-9_,]*(?:\.[0-9]+)?)\s*([kKmM]?)\s*", text or "")
    if not m:
        raise ValueError(f"not a size: {text!r} (use a number like 200000, 200k or 2m)")
    number = float(m.group(1).replace("_", "").replace(",", ""))
    number *= {"": 1, "k": 1_000, "m": 1_000_000}[m.group(2).lower()]
    if number <= 0 and not zero:
        raise ValueError("the size must be more than 0")
    return int(number)


def var(name: str) -> str | None:
    """This session's value for a [vars] name, or None when it hasn't been changed."""
    with _lock:
        return _vars.get(name)


def all_vars() -> dict[str, str]:
    with _lock:
        return dict(_vars)


def set_var(name: str, value: str | None) -> None:
    """Change a [vars] value for this session; None puts the file's value back."""
    with _lock:
        if value is None:
            _vars.pop(name, None)
        else:
            _vars[name] = str(value)


def agent_params(agent: str) -> dict[str, Any]:
    """The agent settings this session changed for `agent`: every-agent ones, then its own."""
    with _lock:
        shared = {k: v for k, v in _agents.items() if "." not in k}
        own = {k.split(".", 1)[1]: v for k, v in _agents.items() if k.startswith(agent + ".")}
    return shared | own


def all_agent_params() -> dict[str, Any]:
    with _lock:
        return dict(_agents)


def set_agent_param(param: str, value: Any, agent: str | None = None) -> None:
    """Change an agent setting for this session, for every agent or for `agent`; None puts the file's back."""
    key = f"{agent}.{param}" if agent else param
    with _lock:
        if value is None:
            _agents.pop(key, None)
        else:
            _agents[key] = value


def set_effort(level: str | None, extra: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """
    Apply an effort level: EFFORT_LEVELS' values, plus the [vars] values `extra` gives for it (a flow's own, by
    level). None or "medium" goes back to the files' values. Returns what was set, {"vars": ..., "agents": ...}.
    """
    if level is not None and level not in EFFORT_LEVELS:
        raise ValueError(f"effort is one of {', '.join(EFFORT_LEVELS)}")
    level = None if level == "medium" else level
    bundle = EFFORT_LEVELS[level or "medium"]
    values = {**bundle["vars"], **{k: str(v) for k, v in ((extra or {}).get(level or "medium") or {}).items()}}
    with _lock:
        for name in _effort["vars"]:
            _vars.pop(name, None)
        for name in _effort["agents"]:
            _agents.pop(name, None)
        _vars.update(values)
        _agents.update(bundle["agents"])
        _effort.update(level=level, vars=list(values), agents=list(bundle["agents"]))
    return {"vars": values, "agents": dict(bundle["agents"])}


def use_profile(name: str | None) -> None:
    """Record the [profile.<name>] the running deployment was built with (LiveDeployment does)."""
    global _profile
    with _lock:
        _profile = name


def profile() -> str | None:
    """The profile requests run with now, for a tool that loads the project to use one of its models."""
    with _lock:
        return _profile


def effort() -> str:
    with _lock:
        return _effort["level"] or "medium"


def clear() -> None:
    """Forget every change (a new process starts this way; tests call it)."""
    global _profile
    with _lock:
        _profile = None
        _vars.clear()
        _agents.clear()
        _effort.update(level=None, vars=[], agents=[])


def snapshot() -> dict[str, Any]:
    """Every change, as JSON values, for `restore` in the process a /restart starts."""
    with _lock:
        return {"vars": dict(_vars), "agents": dict(_agents), "effort": dict(_effort)}


def restore(saved: dict[str, Any]) -> None:
    """Make the changes in a `snapshot` again."""
    with _lock:
        _vars.update(saved.get("vars") or {})
        _agents.update(saved.get("agents") or {})
        _effort.update(saved.get("effort") or {})


def apply_to_project(project: Any) -> None:
    """Lay this session's changes over a loaded project: [vars] values, then each agent's settings."""
    changed = all_vars()
    if changed and getattr(project, "vars", None) is not None:
        project.vars.values = {**project.vars.values, **changed}
    if not all_agent_params():
        return
    for name, config in (getattr(project, "agents", None) or {}).items():
        block = config.get("agent") if isinstance(config, dict) else None
        params = getattr(block, "params", None)
        if params is None:
            continue
        for key, value in agent_params(name).items():
            # A tool loop limit only changes agents that loop: one that makes a single call (a router) keeps 1
            if key == "max_tool_iterations" and int(params.get(key, 2) or 0) <= 1:
                continue
            if key == "max_tool_iterations":
                params.pop("max_tool_iterations_function", None)    # the person's number, not the function's
            params[key] = value
