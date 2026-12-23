# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus migrate` moves a project made for Modulus 0.22 or earlier to 0.23: flow nodes are
[node.<name>] blocks, node kinds are trigger and reply, the code pack's reusable flow is
code.coding, and each deployment becomes a flow whose triggers and replies are its old nodes.
"""
from pathlib import Path

import pytest

from modulus.cli.commands.migrate import migrate_project
from modulus.core.live import LiveFlow

STEPS_PY = """
def shout(text):
    return text.upper()
"""

SHOUT_FLOW = """
[flow]
description = "Shout"

# The only step
[step.shout]
type = "function"
function = "functions/steps.shout"
"""

API_DEPLOYMENT = """
[deployment]
port = 8821
sweep_every = 10

[api.ask]
path = "/ask"
input = "shout"
trace = true

[flow.shout]
input = "ask"
"""

SOURCE_TOML = """
[node]
name = "inbox"
kind = "source"
version = "0.1.0"
entry = "node.py:routes"

[[field]]
key = "token"
kind = "string"
"""

SOURCE_PY = """
def routes(config, ctx):
    return [("POST", "/messages", lambda request: {"accepted": ctx.start_run(request.json()["text"])})]
"""

SINK_TOML = """
[node]
name = "outbox"
kind = "sink"
version = "0.1.0"
entry = "node.py:send"
"""

SINK_PY = """
def send(reply_to, message, config, ctx):
    with open(ctx.path("outbox.txt"), "a") as f:
        f.write(message + "\\n")
"""


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.lstrip("\n"))


@pytest.fixture
def project(tmp_path, monkeypatch):
    _write(tmp_path, {
        "modulus.toml": "[vars]\n",
        "functions/steps.py": STEPS_PY,
        "flows/shout.toml": SHOUT_FLOW,
        "deployments/main.toml": API_DEPLOYMENT,
    })
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _problems(root: Path) -> list[str]:
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    return verify_project(load_project(root))


def _client(live, port):
    from fastapi.testclient import TestClient

    from modulus.core.resources.runtime import build_app
    return TestClient(build_app(live, port=port))


def _flow(root: Path, name: str):
    from modulus.core.parser import TomlParser
    return TomlParser().parse_flow_text(name, (root / f"flows/{name}.toml").read_text())


def test_an_old_project_is_refused_until_it_is_migrated(project):
    problems = _problems(project)
    assert any("deployments/" in p and "modulus migrate" in p for p in problems), problems
    assert any("flows/shout.toml" in p and "modulus migrate" in p for p in problems), problems


def test_step_blocks_become_node_blocks_and_keep_their_comments(project):
    migrate_project(project)
    text = (project / "flows/shout.toml").read_text()
    assert "[node.shout]" in text and "[step." not in text and "# The only step" in text


def test_a_deployment_becomes_a_flow_with_its_triggers_and_replies(project):
    actions = migrate_project(project)
    assert any("deployments/main.toml" in a and "flows/main.toml" in a for a in actions), actions
    flow = _flow(project, "main")
    assert flow.steps["ask"].type == "api.request"
    assert flow.steps["ask"].params == {"path": "/ask", "trace": True, "port": 8821}
    assert [e.to for e in flow.steps["ask"].next] == ["shout"]
    assert flow.steps["shout"].is_flow and flow.steps["shout"].flow == "shout"
    assert [e.to for e in flow.steps["shout"].next] == ["ask_reply"]
    assert flow.steps["ask_reply"].type == "api.response"
    assert flow.params["sweep_every"] == 10
    assert not (project / "deployments").exists()
    assert (project / ".modulus/migrated/deployments/main.toml").read_text() == API_DEPLOYMENT.lstrip("\n")
    assert _problems(project) == []


def test_a_migrated_deployment_still_answers(project):
    migrate_project(project)
    live = LiveFlow("main", root=project)
    live.start()
    body = _client(live, 8821).post("/ask", json={"message": "hi"}).json()
    assert body["output"] == "HI"


def test_a_deployment_named_like_a_flow_gets_another_name(project):
    (project / "deployments/main.toml").rename(project / "deployments/shout.toml")
    actions = migrate_project(project)
    assert (project / "flows/shout_app.toml").is_file() and _flow(project, "shout").steps["shout"].type == "function"
    assert any("shout_app" in a for a in actions)
    assert _problems(project) == []


def test_terminal_web_console_and_file_nodes_are_carried_over(project):
    _write(project, {"deployments/main.toml": """
[deployment]
port = 8822

[terminal.chat]
title = "Shouter"
undo = "functions/steps.shout"
input = "shout"

[web.page]
path = "/chat"
title = "Shouter"
input = "shout"

[flow.shout]
input = ["chat", "page"]

[console.log]
input = "shout"

[file.saved]
path = "out/answers.txt"
append = true
input = "shout"
"""})
    migrate_project(project)
    flow = _flow(project, "main")
    assert flow.steps["chat"].type == "terminal.chat"
    assert flow.steps["chat"].params == {"title": "Shouter", "undo": "functions/steps.shout"}
    assert flow.steps["page"].type == "web.chat" and flow.steps["page"].params["port"] == 8822
    assert {e.to for e in flow.steps["shout"].next} == {"chat_reply", "page_reply", "log", "saved"}
    assert flow.steps["chat_reply"].type == "terminal.reply" and flow.steps["page_reply"].type == "web.reply"
    assert flow.steps["log"].type == "terminal.print"
    assert flow.steps["saved"].type == "write_file"
    assert flow.steps["saved"].params == {"path": "out/answers.txt", "append": True}
    assert _problems(project) == []


def test_a_text_node_is_reported_because_flows_have_no_place_for_it(project):
    text = (project / "deployments/main.toml").read_text()
    _write(project, {"deployments/main.toml": text + '\n[text.hello]\ntext = "hi"\n'})
    actions = migrate_project(project)
    assert any("text.hello" in a and "-p" in a for a in actions), actions


def test_source_and_sink_nodes_become_triggers_and_replies(project):
    _write(project, {
        "nodes/inbox/node.toml": SOURCE_TOML, "nodes/inbox/node.py": SOURCE_PY,
        "nodes/outbox/node.toml": SINK_TOML, "nodes/outbox/node.py": SINK_PY,
        "deployments/main.toml": """
[deployment]
port = 8823

[node.inbox]
type = "inbox"
token = "abc"

[flow.shout]
input = "inbox"

[node.outbox]
type = "outbox"
input = "shout"
""",
    })
    migrate_project(project)
    assert 'kind = "trigger"' in (project / "nodes/inbox/node.toml").read_text()
    assert 'kind = "reply"' in (project / "nodes/outbox/node.toml").read_text()
    flow = _flow(project, "main")
    assert flow.steps["inbox"].type == "inbox" and flow.steps["inbox"].params == {"token": "abc", "port": 8823}
    assert [e.to for e in flow.steps["shout"].next] == ["outbox"] and flow.steps["outbox"].type == "outbox"
    assert _problems(project) == []


def test_the_code_packs_flow_is_now_code_coding(project):
    _write(project, {"flows/ship.toml": '[step.build]\nflow = "code.code"\nworkspace = "."\n'})
    migrate_project(project)
    assert _flow(project, "ship").steps["build"].flow == "code.coding"


def test_migrating_twice_changes_nothing_more(project):
    migrate_project(project)
    before = {p: p.read_text() for p in project.rglob("*.toml")}
    assert migrate_project(project) == []
    assert {p: p.read_text() for p in project.rglob("*.toml")} == before


def test_a_dry_run_says_what_it_would_do_and_writes_nothing(project):
    actions = migrate_project(project, write=False)
    assert actions and (project / "deployments/main.toml").is_file()
    assert "[step.shout]" in (project / "flows/shout.toml").read_text()


def test_the_command_prints_what_it_did(project, capsys):
    from modulus.cli.commands.migrate import migrate
    assert migrate(".") is True
    out = capsys.readouterr().out
    assert "flows/main.toml" in out and "modulus verify" in out
