# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Trying an agent or a flow on one message, built from the files as they are on disk: the editor's Test
pane. It runs inside `modulus run` (POST /_modulus/test, with the deployment's token), where the
providers' keys and the Ollama servers are already set up, so a saved prompt can be tried without
restarting or applying anything.
"""
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from modulus.core.models import FlowConfig, StepConfig
from modulus.core.project import load_project, relative_path

# An agent is tried as a flow of one step, named so it can't clash with the project's flows
AGENT_FLOW = "_test_agent"
# What a test may spend, unless the flow's own max_cost is lower
TEST_MAX_COST = 1.0


class ProblemsError(Exception):
    """The files have problems, or there's no such agent or flow: one sentence each."""

    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = problems


def run_test(root: Path, kind: str, name: str, message: str,
             on_event: Optional[Callable[[Dict[str, Any]], None]] = None, cancel=None,
             session_id: Optional[str] = None, max_cost: float = TEST_MAX_COST) -> Dict[str, Any]:
    """Build the agent or flow from the files and run it on `message`: {output, trace, cost, elapsed}."""
    from modulus.cli.commands.verify import verify_project
    from modulus.core.build import build_flows
    from modulus.core.resources.agent import Budget

    if kind not in ("agent", "flow"):
        raise ProblemsError([f"kind is agent or flow, not {kind!r}"])
    project = load_project(root)
    if kind == "agent":
        if name not in project.agents:
            raise ProblemsError([f"There's no agent {name} ({relative_path('agent', name)})"])
        project.flows[AGENT_FLOW] = FlowConfig(AGENT_FLOW, start=[name], steps={name: StepConfig(name, name)})
        flow_name = AGENT_FLOW
    else:
        if name not in project.flows:
            raise ProblemsError([f"There's no flow {name} ({relative_path('flow', name)})"])
        flow_name = name
    flows_used = project.with_subflows([flow_name])
    paths = ({relative_path("flow", f) for f in flows_used if f != AGENT_FLOW}
             | {relative_path("agent", a) for a in project.flow_agents(flows_used)})
    problems = [f"{path}: {error}" for path, error in project.errors.items() if path in paths]
    problems += [p for p in verify_project(project) if p.split(": ", 1)[0] in paths]
    if problems:
        raise ProblemsError(problems)
    flows, _, _ = build_flows(project, [flow_name])
    flow = flows[flow_name]
    budget = Budget(max_cost)
    started = time.monotonic()
    result = flow.run(message, session_id=session_id, on_event=on_event, cancel=cancel, budget=budget)
    return {"output": result.output, "trace": result.trace, "cost": round(budget.spent, 6),
            "elapsed": round(time.monotonic() - started, 3)}
