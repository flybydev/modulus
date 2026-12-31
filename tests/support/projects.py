# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Small projects written as files, and what Modulus makes of them."""
import json
from pathlib import Path
from types import SimpleNamespace

from modulus.core.models import StepConfig
from modulus.core.nodes import NodeType, NodeTypes, load_node_types
from modulus.core.project import load_project
from modulus.core.resources.agent import Agent
from modulus.core.verify import verify_project
from tests.support.fakes import ScriptedLLM

AGENT = """
[agent]
prompt = "hi"
llm = "m"

[provider.p]
type = "ollama"

[llm.m]
provider = "p"
model = "qwen3:8b"
"""


def agents(**replies):
    """agent name -> Agent whose LLM replies with the given texts in order."""
    return {name: Agent(name, ScriptedLLM(*texts)) for name, texts in replies.items()}


def last_input(agent):
    return agent.llm.messages[-1][-1].content


def problems_of(root: Path) -> list[str]:
    return verify_project(load_project(root))


def project_problems(tmp_path, files):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/p.prompt").write_text("hi")
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return problems_of(tmp_path)


HELPER = """[agent]
prompt = "@file:prompts/helper.prompt"
llm = "m"
memory = "session"

[provider.p]
type = "ollama"

[llm.m]
provider = "p"
model = "qwen3:8b"

[memory.session]
type = "conversation"
"""
CHAT_APP = """[node.chat]
type = "web.chat"
port = 8123
next = ["f"]

[node.f]
flow = "f"
next = ["reply"]

[node.reply]
type = "web.reply"
"""


def chat_project(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.chdir(tmp_path)
    files = {
        "modulus.toml": "",
        "agents/helper.toml": HELPER,
        "prompts/helper.prompt": "Be helpful.",
        "flows/f.toml": '[node.helper]\nagent = "helper"\n',
        "flows/default.toml": CHAT_APP,
    }
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return tmp_path


def node(name, type, **params):
    settings = {k: params.pop(k) for k in ("next", "routes", "retries", "retry_delay", "timeout", "on_error") if k in params}
    return StepConfig(name, type=type, params=params, **settings)


def node_functions(**functions):
    """Node types that each run a function of the text, the settings and the context."""
    types = NodeTypes()
    for name, run in functions.items():
        types.types[name] = NodeType(name=name, folder=Path("."), _module=SimpleNamespace(run=run))
    return types


def node_types(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return load_node_types(tmp_path)


def edit_file(root: Path, name: str, old: str, new: str) -> None:
    path = root / name
    text = path.read_text()
    assert old in text, f"test setup: {old!r} isn't in {name}"
    path.write_text(text.replace(old, new, 1))


def outbox(root: Path) -> list[dict]:
    """What the project's fake channel sent, in order: a line of outbox.jsonl for each."""
    path = root / "outbox.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def write_files(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"))
