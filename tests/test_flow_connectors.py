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


def test_step_blocks_are_refused_with_the_fix():
    with pytest.raises(ValueError) as e:
        TomlParser().parse_flow_text("f", '[step.a]\nagent = "x"\n')
    message = str(e.value)
    assert "[node." in message and "modulus migrate" in message and "MIGRATION.md" in message


def test_a_flow_file_with_step_blocks_is_a_verify_problem(project):
    _edit_flow(project, "[node.shout]", "[step.shout]")
    assert _mentions(_problems(project), "flows/shout.toml", "modulus migrate")


def test_verify_names_nodes_as_nodes(project):
    _edit_flow(project, 'next = ["outbox"]', 'next = ["nowhere"]')
    problems = _problems(project)
    assert _mentions(problems, "Node 'shout'", "nowhere", "[node.nowhere]"), problems


def test_flow_settings_for_running_triggers_are_kept(project):
    _edit_flow(project, 'description = "Shout what comes in, and send it out"',
               'description = "x"\nsweep_every = 10\none_at_a_time = true\nhost = "127.0.0.1"\nkeep_runs = 50')
    from modulus.core.project import load_project
    flow = load_project(project).flows["shout"]
    assert flow.params["sweep_every"] == 10 and flow.params["one_at_a_time"] is True
    assert flow.params["host"] == "127.0.0.1" and flow.params["keep_runs"] == 50
    assert _problems(project) == []


@pytest.mark.parametrize("setting, value", [
    ("sweep_every", "-1"),
    ("one_at_a_time", '"yes"'),
    ("host", "5"),
    ("keep_runs", "-3"),
])
def test_bad_flow_settings_for_running_triggers_are_reported(project, setting, value):
    _edit_flow(project, 'description = "Shout what comes in, and send it out"', f'description = "x"\n{setting} = {value}')
    assert _mentions(_problems(project), "flows/shout.toml", setting)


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

def test_a_flow_with_a_trigger_and_a_reply_verifies(project):
    assert _problems(project) == []


def test_a_trigger_starts_the_flow_without_start(project):
    from modulus.core.project import load_project
    from modulus.core.resources.flow.graph import starts_of
    assert starts_of(load_project(project).flows["shout"]) == ["inbox"]


def test_nothing_can_lead_into_a_trigger(project):
    _edit_flow(project, 'next = ["outbox"]', 'next = ["outbox", "inbox"]')
    assert _mentions(_problems(project), "Node 'shout'", "inbox", "trigger")


def test_a_trigger_must_lead_somewhere(project):
    _edit_flow(project, 'port = 8801\nnext = ["shout"]', "port = 8801")
    assert _mentions(_problems(project), "Node 'inbox'", "next")


def test_a_reply_ends_its_path(project):
    _edit_flow(project, '[node.outbox]\ntype = "outbox"', '[node.outbox]\ntype = "outbox"\nnext = ["shout"]')
    assert _mentions(_problems(project), "Node 'outbox'", "reply")


def test_a_flow_with_triggers_doesnt_take_start(project):
    _edit_flow(project, 'description = "Shout what comes in, and send it out"', 'description = "x"\nstart = "shout"')
    assert _mentions(_problems(project), "flows/shout.toml", "start", "trigger")


def test_a_reply_nothing_reaches_is_reported(project):
    _edit_flow(project, 'next = ["outbox"]', "")
    assert _mentions(_problems(project), "outbox", "never reached")


def test_a_flow_with_triggers_cant_run_as_a_step(project):
    _write(project, {"flows/outer.toml": '[node.inner]\nflow = "shout"\n'})
    problems = _problems(project)
    assert _mentions(problems, "flows/outer.toml", "shout", "trigger"), problems


def test_a_flow_can_have_several_triggers(project):
    _edit_flow(project, "[node.shout]", '[node.other]\ntype = "inbox"\ntoken = "x"\nport = 8802\nnext = ["shout"]\n\n[node.shout]')
    assert _problems(project) == []


def test_only_one_trigger_can_take_over_the_terminal(project):
    _edit_flow(project, "[node.shout]", '[node.chat_a]\ntype = "chat"\nnext = ["shout"]\n\n'
                                        '[node.chat_b]\ntype = "chat"\nnext = ["shout"]\n\n[node.shout]')
    assert _mentions(_problems(project), "flows/shout.toml", "chat_a", "chat_b")


def test_a_trigger_type_without_routes_or_run_is_reported(project):
    (project / "nodes/inbox/node.py").write_text("def send(*a):\n    pass\n")
    problems = _problems(project)
    assert _mentions(problems, "inbox", "routes()", "run()"), problems


def test_a_reply_type_without_send_is_reported(project):
    (project / "nodes/outbox/node.py").write_text("def progress(*a):\n    pass\n")
    assert _mentions(_problems(project), "outbox", "send()")


def test_trigger_settings_are_checked_like_any_nodes(project):
    _edit_flow(project, 'port = 8801', 'port = "eighty"')
    assert _mentions(_problems(project), "Node 'inbox'", "port", "number")
    _edit_flow(project, 'port = "eighty"', 'port = 8801\ncolour = "red"')
    assert _mentions(_problems(project), "Node 'inbox'", "colour")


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


def test_a_reply_type_with_conversation_hooks_is_told_to_move_them(project):
    (project / "nodes/outbox/node.py").write_text(REPLY_PY + "\ndef progress(*a):\n    pass\n")
    assert _mentions(_problems(project), "outbox", "progress()", "trigger")
