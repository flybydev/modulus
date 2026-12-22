# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Packs that carry agents and flows: an installed pack's agents/ and flows/ load as "<pack>.<name>",
their relative paths (functions/, prompts/, @file:) resolve inside the pack, and a project's flow can
run a pack's flow as a subflow (`flow = "<pack>.<flow>"`). A pack can give defaults for the [vars]
its agents use, which the project's modulus.toml overrides. Acceptance tests with a local registry.
"""
from pathlib import Path

import pytest
from typer.testing import CliRunner

from modulus.cli.main import app
from modulus.core.build import build_flows
from modulus.core.project import load_project
from tests.fakes import ScriptedLLM, tool_call

PACK_FILES = {
    "pack.toml": """
[pack]
name = "helper"
version = "0.1.0"
description = "A greeting team"
modulus = ">=0.1"

[dependencies]
python = []

[vars]
GREET_MODEL = "pack-default-model"
""",
    "agents/greeter.toml": """
[agent]
llm = "m"
prompt = "@file:prompts/greeter.md"
tools = ["shout"]

[provider.local]
type = "ollama"

[llm.m]
provider = "local"
model = "@var:GREET_MODEL"

[tool.shout]
type = "function"
function = "functions/tools.shout"
""",
    "agents/checker.toml": """
[agent]
llm = "m"

[provider.local]
type = "ollama"

[llm.m]
provider = "local"
model = "@var:GREET_MODEL"
""",
    "prompts/greeter.md": "You greet people from the helper pack.\n",
    "functions/tools.py": '''
def shout(text: str) -> str:
    """Shout the text."""
    return text.upper() + "!"


def finish(text, ctx):
    return "finished: " + text
''',
    "flows/greet.toml": """
[flow]
start = "say"

[node.say]
agent = "greeter"
next = ["check"]

[node.check]
agent = "checker"
next = ["wrap"]

[node.wrap]
type = "function"
function = "functions/tools.finish"
""",
}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "registry"
    for name, text in PACK_FILES.items():
        path = reg / "helper-0.1.0" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"))
    (reg / "index.toml").write_text('[[pack]]\nname = "helper"\nversion = "0.1.0"\nsource = "helper-0.1.0"\n')
    monkeypatch.setenv("MODULUS_REGISTRY", str(reg))
    return reg


def _project(root: Path, modulus_toml: str = "[vars]\n") -> Path:
    files = {
        "modulus.toml": modulus_toml,
        # The project's own agent with the same bare name as one of the pack's
        "agents/greeter.toml": '[agent]\nllm = "m"\n\n[provider.local]\ntype = "ollama"\n\n'
                               '[llm.m]\nprovider = "local"\nmodel = "project-model"\n',
        "flows/main.toml": '[flow]\nstart = "inner"\n\n[node.inner]\nflow = "helper.greet"\nnext = ["mine"]\n\n'
                           '[node.mine]\nagent = "greeter"\n',
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


@pytest.fixture
def project(tmp_path, monkeypatch, registry):
    root = _project(tmp_path / "app")
    monkeypatch.chdir(root)
    result = CliRunner().invoke(app, ["install", "helper"])
    assert result.exit_code == 0, result.output
    return root


def test_pack_agents_and_flows_load_under_the_packs_name(project):
    loaded = load_project(project)
    assert "helper.greet" in loaded.flows
    assert {"helper.greeter", "helper.checker", "greeter"} <= set(loaded.agents)


def test_a_project_flow_runs_a_pack_flow_as_a_subflow(project):
    loaded = load_project(project)
    from modulus.core.verify import verify_project
    assert verify_project(loaded) == []
    flows, agents, _ = build_flows(loaded, ["main"])
    agents["helper.greeter"].llm = ScriptedLLM(tool_call("shout", text="hello"), "I shouted")
    agents["helper.checker"].llm = ScriptedLLM("checked")
    agents["greeter"].llm = ScriptedLLM("project agent done")
    result = flows["main"].run("hi")
    assert result.output == "project agent done"
    # The pack's tool and function step ran from the pack's own functions/
    greeter_calls = agents["helper.greeter"].llm.messages
    assert "HELLO!" in str(greeter_calls[1][-1])
    assert "finished: checked" in str(agents["greeter"].llm.messages[0])
    # The pack agent's prompt came from the pack's prompts/
    assert "from the helper pack" in agents["helper.greeter"].llm.systems[0]


def test_pack_var_defaults_apply_and_the_project_overrides_them(tmp_path, monkeypatch, registry):
    default_root = _project(tmp_path / "a")
    monkeypatch.chdir(default_root)
    assert CliRunner().invoke(app, ["install", "helper"]).exit_code == 0
    flows, agents, _ = build_flows(load_project(default_root), ["main"])
    assert agents["helper.greeter"].llm.get_model() == "pack-default-model"

    override_root = _project(tmp_path / "b", '[vars]\nGREET_MODEL = "project-choice"\n')
    monkeypatch.chdir(override_root)
    assert CliRunner().invoke(app, ["install", "helper"]).exit_code == 0
    flows, agents, _ = build_flows(load_project(override_root), ["main"])
    assert agents["helper.greeter"].llm.get_model() == "project-choice"


def test_a_pack_flow_can_run_in_a_served_flow(project):
    (project / "flows").mkdir(exist_ok=True)
    (project / "flows/main.toml").write_text(
        '[node.ask]\ntype = "api.request"\npath = "/ask"\nport = 8771\nnext = ["greet"]\n\n'
        '[node.greet]\nflow = "helper.greet"\nnext = ["answer"]\n\n[node.answer]\ntype = "api.response"\n')
    loaded = load_project(project)
    from modulus.core.verify import verify_project
    assert verify_project(loaded) == []
    config = loaded.flow_service("main")
    assert "helper.greet" in loaded.deployment_flows(config)
    assert {"helper.greeter", "helper.checker"} <= set(loaded.flow_agents(loaded.deployment_flows(config)))


def test_a_broken_pack_flow_is_reported_with_the_pack(project):
    flow = project / "packs/helper/flows/greet.toml"
    flow.write_text(flow.read_text().replace('agent = "checker"', 'agent = "nobody"'))
    from modulus.core.verify import verify_project
    problems = verify_project(load_project(project))
    assert any("helper" in p and "nobody" in p for p in problems), problems


def test_pack_paths_cant_reach_outside_the_pack(project):
    agent = project / "packs/helper/agents/greeter.toml"
    agent.write_text(agent.read_text().replace("functions/tools.shout", "../../functions/evil.run"))
    from modulus.core.verify import verify_project
    problems = verify_project(load_project(project))
    assert any("helper" in p and "outside" in p for p in problems), problems
