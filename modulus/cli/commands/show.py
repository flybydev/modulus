# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from modulus.core.models.flow import EXIT
from modulus.core.project import load_project


def show():
    project = load_project(".")

    print("AGENTS")
    _tree([(name, _agent_summary(config)) for name, config in project.agents.items()])

    print("FLOWS")
    _tree([(name, _flow_summary(flow)) for name, flow in project.flows.items()])

    print("DEPLOYMENTS")
    _tree([(name, _deployment_summary(deployment)) for name, deployment in project.deployments.items()])

    for path, error in project.errors.items():
        print(f"! {path}: {error}")


def _tree(rows) -> None:
    for i, (name, summary) in enumerate(rows):
        branch = "└─" if i == len(rows) - 1 else "├─"
        print(f"{branch} {name} {summary}")
    print()


def _agent_summary(config) -> str:
    agent = config["agent"]
    llm = config.get("llm", {}).get(agent.llm)
    model = f"{llm.model}" if llm else agent.llm
    tools = ", ".join(agent.tools)
    memory = ", ".join(agent.memory)
    return f"(model={model}, tools=[{tools}], memory=[{memory}])"


def _flow_summary(flow) -> str:
    edges = []
    for name, step in flow.steps.items():
        for edge in step.next:
            when = f"[{edge.condition.describe()}]" if edge.condition else "[else]" if edge.otherwise else ""
            edges.append(f"{name} -{when}-> {edge.to}" if when else f"{name} -> {edge.to}")
        if step.on_error:
            edges.append(f"{name} -[error]-> {'exit' if step.on_error == EXIT else step.on_error}")
        for route in step.routes:
            edges.append(f"{name} -[{route.label}]-> {'exit' if route.to == EXIT else route.to}")
    return f"({'; '.join(edges) or ', '.join(flow.steps)})"


def _deployment_summary(deployment) -> str:
    wires = [f"{source} -> {n.name}" for n in deployment.nodes.values() for source in n.inputs]
    port = f"port={deployment.port}, " if deployment.port else ""
    return f"({port}{'; '.join(wires)})"
