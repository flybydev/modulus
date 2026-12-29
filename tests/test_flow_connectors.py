# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Flows hold every kind of node: agents, subflows, step node types, and the connectors that used to
live in deployments, triggers (where work comes in) and replies (where results go). A flow file's
nodes are [node.<name>] blocks; [step.<name>] is the old name and is refused with the way to fix it.
These are the parsing and verify rules; running a flow's triggers is tested elsewhere.
"""
from pathlib import Path

import pytest

from modulus.core.nodes import load_node_types, read_manifest
from modulus.core.parser import TomlParser

TRIGGER_TOML = """
[node]
name = "inbox"
kind = "trigger"
version = "0.1.0"
description = "Takes messages over HTTP"
entry = "node.py:routes"

[[field]]
key = "token"
kind = "string"

[[field]]
key = "port"
kind = "number"
"""

TRIGGER_PY = """
def routes(config, ctx):
    return [("POST", "/messages", lambda request: {"ok": True})]
"""

CHAT_TOML = """
[node]
name = "chat"
kind = "trigger"
version = "0.1.0"
description = "A chat that takes over the terminal"
entry = "node.py:run"
"""

CHAT_PY = """
def run(config, ctx):
    pass
"""

REPLY_TOML = """
[node]
name = "outbox"
kind = "reply"
version = "0.1.0"
description = "Writes what it gets to outbox.jsonl"
entry = "node.py:send"
"""

REPLY_PY = """
def send(reply_to, message, config, ctx):
    pass
"""

STEPS_PY = """
def shout(text):
    return text.upper()
"""

FLOW_TOML = """
[flow]
description = "Shout what comes in, and send it out"

[node.inbox]
type = "inbox"
token = "@var:INBOX_TOKEN"
port = 8801
next = ["shout"]

[node.shout]
type = "function"
function = "functions/steps.shout"
next = ["outbox"]

[node.outbox]
type = "outbox"
"""


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"))


@pytest.fixture
def project(tmp_path, monkeypatch):
    _write(tmp_path, {
        "modulus.toml": '[vars]\nINBOX_TOKEN = "abc"\n',
        "nodes/inbox/node.toml": TRIGGER_TOML, "nodes/inbox/node.py": TRIGGER_PY,
        "nodes/chat/node.toml": CHAT_TOML, "nodes/chat/node.py": CHAT_PY,
        "nodes/outbox/node.toml": REPLY_TOML, "nodes/outbox/node.py": REPLY_PY,
        "functions/steps.py": STEPS_PY,
        "flows/shout.toml": FLOW_TOML,
    })
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _problems(root: Path) -> list[str]:
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    return verify_project(load_project(root))


def _edit_flow(root: Path, old: str, new: str, name: str = "shout") -> None:
    path = root / f"flows/{name}.toml"
    text = path.read_text()
    assert old in text, f"test setup: {old!r} isn't in {path.name}"
    path.write_text(text.replace(old, new, 1))


def _mentions(problems: list[str], *words: str) -> bool:
    return any(all(w in p for w in words) for p in problems)


# ----------------------------
# The flow file
# ----------------------------

def test_node_blocks_are_a_flows_nodes():
    flow = TomlParser().parse_flow_text("f", '[node.a]\nagent = "x"\nnext = ["b"]\n'
                                             '[node.b]\ntype = "template"\ntemplate = "{input}"\n')
    assert list(flow.steps) == ["a", "b"]
    assert flow.steps["a"].agent == "x" and [e.to for e in flow.steps["a"].next] == ["b"]
    assert flow.steps["b"].type == "template" and flow.steps["b"].params == {"template": "{input}"}


DESCRIPTION = 'description = "Shout what comes in, and send it out"'
# What is wrong with the flow: the edit that makes it so, and words of the problem that verify reports
BROKEN_FLOWS = {
    "[step.] blocks": ("[node.shout]", "[step.shout]", "flows/shout.toml", "[node.", "modulus migrate"),
    "next names no node": ('next = ["outbox"]', 'next = ["nowhere"]', "Node 'shout'", "nowhere", "[node.nowhere]"),
    "bad sweep_every": (DESCRIPTION, 'description = "x"\nsweep_every = -1', "flows/shout.toml", "sweep_every"),
    "bad one_at_a_time": (DESCRIPTION, 'description = "x"\none_at_a_time = "yes"', "flows/shout.toml", "one_at_a_time"),
    "bad host": (DESCRIPTION, 'description = "x"\nhost = 5', "flows/shout.toml", "host"),
    "bad keep_runs": (DESCRIPTION, 'description = "x"\nkeep_runs = -3', "flows/shout.toml", "keep_runs"),
    "a node leads into a trigger": ('next = ["outbox"]', 'next = ["outbox", "inbox"]', "Node 'shout'", "inbox", "trigger"),
    "a trigger leads nowhere": ('port = 8801\nnext = ["shout"]', "port = 8801", "Node 'inbox'", "next"),
    "a reply leads on": ('[node.outbox]\ntype = "outbox"', '[node.outbox]\ntype = "outbox"\nnext = ["shout"]',
                         "Node 'outbox'", "reply"),
    "start beside a trigger": (DESCRIPTION, 'description = "x"\nstart = "shout"', "flows/shout.toml", "start", "trigger"),
    "nothing reaches a reply": ('next = ["outbox"]', "", "outbox", "never reached"),
    "two triggers take over the terminal": (
        "[node.shout]", '[node.chat_a]\ntype = "chat"\nnext = ["shout"]\n\n'
                        '[node.chat_b]\ntype = "chat"\nnext = ["shout"]\n\n[node.shout]',
        "flows/shout.toml", "chat_a", "chat_b"),
    "a trigger's setting of the wrong type": ("port = 8801", 'port = "eighty"', "Node 'inbox'", "port", "number"),
    "a setting the trigger doesn't have": ("port = 8801", 'port = 8801\ncolour = "red"', "Node 'inbox'", "colour"),
}


def test_what_is_wrong_with_a_flow_is_reported(project):
    for wrong, (old, new, *words) in BROKEN_FLOWS.items():
        (project / "flows/shout.toml").write_text(FLOW_TOML.lstrip("\n"))
        _edit_flow(project, old, new)
        problems = _problems(project)
        assert _mentions(problems, *words), (wrong, problems)


def test_flow_settings_for_running_triggers_are_kept(project):
    _edit_flow(project, DESCRIPTION,
               'description = "x"\nsweep_every = 10\none_at_a_time = true\nhost = "127.0.0.1"\nkeep_runs = 50')
    from modulus.core.project import load_project
    flow = load_project(project).flows["shout"]
    assert flow.params["sweep_every"] == 10 and flow.params["one_at_a_time"] is True
    assert flow.params["host"] == "127.0.0.1" and flow.params["keep_runs"] == 50
    assert _problems(project) == []


# ----------------------------
# Node kinds
# ----------------------------

def test_trigger_and_reply_kinds_load(project):
    types = load_node_types(project)
    assert types.errors == {}
    assert types.get("inbox").kind == "trigger" and types.get("outbox").kind == "reply"
    assert types.get("chat").kind == "trigger"


@pytest.mark.parametrize("old, new", [("source", "trigger"), ("sink", "reply")])
def test_old_kind_names_are_refused_with_the_new_name(tmp_path, old, new):
    _write(tmp_path, {"n/node.toml": f'[node]\nname = "n"\nkind = "{old}"\n', "n/node.py": "def send(*a):\n    pass\n"})
    with pytest.raises(ValueError) as e:
        read_manifest(tmp_path / "n")
    assert f'"{new}"' in str(e.value)


def test_the_discord_pack_uses_the_new_kinds():
    root = Path(__file__).resolve().parents[1] / "nodes" / "discord" / "nodes"
    assert read_manifest(root / "interactions").kind == "trigger"
    assert read_manifest(root / "thread").kind == "reply"


def test_no_flow_shipped_with_modulus_uses_step_blocks():
    repo = Path(__file__).resolve().parents[1]
    folders = [repo / "modulus" / "templates", repo / "nodes", repo / "examples"]
    offenders = [str(p.relative_to(repo)) for folder in folders for p in folder.rglob("*.toml")
                 if "[step." in p.read_text(encoding="utf-8")]
    assert offenders == []


# ----------------------------
# Triggers and replies in a flow
# ----------------------------

def test_a_trigger_starts_the_flow_without_start(project):
    from modulus.core.project import load_project
    from modulus.core.resources.flow.graph import starts_of
    assert starts_of(load_project(project).flows["shout"]) == ["inbox"]


def test_a_flow_with_triggers_cant_run_as_a_step(project):
    _write(project, {"flows/outer.toml": '[node.inner]\nflow = "shout"\n'})
    problems = _problems(project)
    assert _mentions(problems, "flows/outer.toml", "shout", "trigger"), problems


def test_a_flow_can_have_several_triggers(project):
    _edit_flow(project, "[node.shout]", '[node.other]\ntype = "inbox"\ntoken = "x"\nport = 8802\nnext = ["shout"]\n\n[node.shout]')
    assert _problems(project) == []


@pytest.mark.parametrize("node, code, words", [
    ("inbox", "def send(*a):\n    pass\n", ("routes()", "run()")),
    ("outbox", "def progress(*a):\n    pass\n", ("send()",)),
    ("outbox", REPLY_PY + "\ndef progress(*a):\n    pass\n", ("progress()", "trigger")),
], ids=["a trigger without routes or run", "a reply without send", "a reply with a trigger's hooks"])
def test_a_node_type_with_the_wrong_functions_is_reported(project, node, code, words):
    (project / f"nodes/{node}/node.py").write_text(code)
    problems = _problems(project)
    assert _mentions(problems, node, *words), problems


def test_agents_and_subflows_still_run_as_nodes(project):
    _write(project, {
        "flows/inner.toml": '[node.s]\ntype = "function"\nfunction = "functions/steps.shout"\n',
        "flows/outer.toml": '[node.first]\nflow = "inner"\nnext = ["second"]\n'
                            '[node.second]\ntype = "template"\ntemplate = "{input}!"\n',
    })
    from modulus.core.project import load_project
    from modulus.core.resources.flow import Flow
    project_config = load_project(project)
    assert _problems(project) == []
    flows: dict = {}
    types = load_node_types(project)
    for name in ("inner", "outer"):
        flows[name] = Flow(project_config.flows[name], {}, node_types=types, root=project, flows=flows)
    assert flows["outer"].run("hi").output == "HI!"
