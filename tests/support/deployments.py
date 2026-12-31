# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Deployments for tests: of a project's folder, or written as TOML."""
import tomllib

from fastapi.testclient import TestClient

from modulus.core.build import build_flows
from modulus.core.models import DeploymentConfig, NodeConfig
from modulus.core.parser import TomlParser
from modulus.core.project import load_project
from modulus.core.resources.flow import Flow
from modulus.core.runs import RunStore
from modulus.core.serving.deployment import Deployment
from modulus.core.serving.fastapi_runtime import build_app
from tests.support.fakes import ScriptedLLM


def deployment_of(root, flow="main", **llms) -> Deployment:
    """A fresh deployment of the project in `root`, as after a restart, with these models for its agents (agent=llm)."""
    project = load_project(root)
    config = project.flow_service(flow)
    assert config is not None
    flows, agents, memories = build_flows(project, project.deployment_flows(config))
    for agent, llm in llms.items():
        agents[agent].llm = llm
    return Deployment(config, flows, memories, root=root, vars=project.vars.values)


def serve_scripted(root, *responses) -> tuple[Deployment, ScriptedLLM, TestClient]:
    """A fresh deployment of the project, the scripted model of its agent `helper`, and a client of its server."""
    llm = ScriptedLLM(*responses)
    deployment = deployment_of(root, helper=llm)
    return deployment, llm, TestClient(build_app(deployment))


def parse_deployment(name: str, text: str) -> DeploymentConfig:
    """A [deployment] table, and a block for each node ([terminal.t], [flow.f])."""
    doc = tomllib.loads(text)
    settings = doc.pop("deployment", {})
    nodes = {}
    for kind, blocks in doc.items():
        for node, block in blocks.items():
            given = block.pop("input", [])
            nodes[node] = NodeConfig(node, kind, inputs=[given] if isinstance(given, str) else given, params=block)
    return DeploymentConfig(name=name, port=settings.pop("port", None), host=settings.pop("host", "0.0.0.0"), nodes=nodes,
                            params=settings)


CHAIN = '[node.a]\nagent = "a"\nnext = ["b"]\n[node.b]\nagent = "b"\nnext = ["c"]\n[node.c]\nagent = "c"'


def deployment_with(team, tmp_path, flow_text=CHAIN):
    parser = TomlParser()
    flows = {"f": Flow(parser.parse_flow_text("f", flow_text), team)}
    config = parse_deployment("d", '[terminal.chat]\ninput = "f"\n[flow.f]\ninput = "chat"')
    return Deployment(config, flows, root=tmp_path)


def stop_at(step_name, cancel):
    """An on_event that stops the run when `step_name` starts."""
    def watch(event):
        if event["event"] == "step" and event["step"] == step_name:
            cancel.set()
    return watch


def new_run(tmp_path):
    return RunStore(tmp_path, "d").create("run1", "chat", "go", None)


def source_with(agent):
    parser = TomlParser()
    flows = {"code": Flow(parser.parse_flow_text("code", '[node.main]\nagent = "coder"'), {"coder": agent})}
    config = parse_deployment("code", '[terminal.term]\ninput = "code"\n[flow.code]\ninput = "term"')

    class Source:
        deployment = Deployment(config, flows)

    return Source()
