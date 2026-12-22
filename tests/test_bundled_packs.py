# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The connectors Modulus ships with, as packs that need no install: terminal (the chat in the
terminal), web (the chat page) and api (a JSON endpoint). Each has a trigger and a reply; a chat's
reply answers the person waiting on it. They're used in flows like any pack's nodes.
"""
import json
import time
from pathlib import Path

import pytest

from modulus.core.live import LiveFlow
from modulus.core.nodes import load_node_types

STEPS_PY = """
def shout(text):
    return text.upper()
"""

API_FLOW = """
[flow]
description = "Shout back over HTTP"

[node.ask]
type = "api.request"
path = "/ask"
port = 8811
next = ["shout"]

[node.shout]
type = "function"
function = "functions/steps.shout"
next = ["answer"]

[node.answer]
type = "api.response"
"""

WEB_FLOW = """
[node.chat]
type = "web.chat"
path = "/chat"
port = 8812
title = "Shouter"
next = ["shout"]

[node.shout]
type = "function"
function = "functions/steps.shout"
next = ["answer"]

[node.answer]
type = "web.reply"
"""

TERMINAL_FLOW = """
[node.chat]
type = "terminal.chat"
title = "Shouter"
next = ["shout"]

[node.shout]
type = "function"
function = "functions/steps.shout"
next = ["answer"]

[node.answer]
type = "terminal.reply"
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
        "flows/api.toml": API_FLOW,
        "flows/web.toml": WEB_FLOW,
        "flows/term.toml": TERMINAL_FLOW,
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


def _edit(root: Path, name: str, old: str, new: str) -> None:
    path = root / name
    text = path.read_text()
    assert old in text, f"test setup: {old!r} isn't in {name}"
    path.write_text(text.replace(old, new, 1))


@pytest.mark.parametrize("name, kind", [
    ("terminal.chat", "trigger"), ("terminal.reply", "reply"), ("terminal.print", "reply"),
    ("web.chat", "trigger"), ("web.reply", "reply"),
    ("api.request", "trigger"), ("api.response", "reply"),
])
def test_the_bundled_connectors_need_no_install(tmp_path, name, kind):
    types = load_node_types(tmp_path)
    assert types.get(name) is not None and types.get(name).kind == kind


def test_the_bundled_connectors_have_their_settings(tmp_path):
    types = load_node_types(tmp_path)
    keys = lambda name: {f["key"] for f in types.get(name).fields}   # noqa: E731
    assert {"title", "undo", "resume_command"} <= keys("terminal.chat")
    assert {"path", "port", "title"} <= keys("web.chat")
    assert {"path", "port", "input_schema", "trace"} <= keys("api.request")


def test_flows_with_bundled_connectors_verify(project):
    assert _problems(project) == []


def test_an_api_request_is_answered_by_its_reply(project):
    live = LiveFlow("api", root=project)
    live.start()
    assert live.ports() == {8811: ["ask"]}
    response = _client(live, 8811).post("/ask", json={"message": "hi"})
    assert response.status_code == 200 and response.json() == "HI"


def test_an_api_request_with_trace_gets_what_ran(project):
    _edit(project, "flows/api.toml", 'path = "/ask"', 'path = "/ask"\ntrace = true')
    live = LiveFlow("api", root=project)
    live.start()
    body = _client(live, 8811).post("/ask", json={"message": "hi"}).json()
    assert body["output"] == "HI" and "shout" in json.dumps(body["trace"])


def test_the_api_is_only_served_on_its_port(project):
    live = LiveFlow("api", root=project)
    live.start()
    assert _client(live, 8899).post("/ask", json={"message": "hi"}).status_code == 404


def test_a_web_chat_is_answered_by_its_reply(project):
    live = LiveFlow("web", root=project)
    live.start()
    body = _client(live, 8812).post("/chat", json={"message": "hi"}).json()
    assert body["output"] == "HI"


def test_a_web_chat_streams_its_progress_and_answer(project):
    live = LiveFlow("web", root=project)
    live.start()
    response = _client(live, 8812).post("/chat", json={"message": "hi", "stream": True})
    events = [json.loads(line) for line in response.text.splitlines() if line.strip()]
    assert events[0]["event"] == "run" and events[-1] == {**events[-1], "event": "done", "output": "HI"}
    assert any(e.get("event") == "step" and e.get("step") == "shout" for e in events)


def test_a_chat_that_no_reply_can_answer_is_a_problem(project):
    _edit(project, "flows/api.toml", 'next = ["answer"]', "")
    problems = _problems(project)
    assert any("flows/api.toml" in p and "Node 'ask'" in p and "api.response" in p for p in problems), problems


def test_a_terminal_chat_flow_answers_one_request_with_p(project, capsys):
    from modulus.cli.commands.run import run
    assert run("term", prompt="hi", pull=False) is True
    assert capsys.readouterr().out.strip() == "HI"


def test_a_print_reply_writes_to_the_terminal(project, capfd):
    _edit(project, "flows/api.toml", 'next = ["answer"]', 'next = ["answer", "log"]')
    _write(project, {"flows/api.toml": (project / "flows/api.toml").read_text() + '\n[node.log]\ntype = "terminal.print"\n'})
    live = LiveFlow("api", root=project)
    live.start()
    assert _client(live, 8811).post("/ask", json={"message": "hi"}).json() == "HI"
    deadline = time.monotonic() + 5
    out = ""
    while time.monotonic() < deadline and "HI" not in out:
        out += capfd.readouterr().out
        time.sleep(0.05)
    assert "[log] HI" in out


def test_the_terminal_chat_takes_over_the_terminal(project):
    from modulus.core.project import load_project
    project_config = load_project(project)
    service = project_config.flow_service("term")
    from modulus.core.resources.deployment import Deployment
    assert [n.name for n in Deployment(service, {}, root=project).nodes_of("terminal")] == ["chat"]
    _edit(project, "flows/term.toml", "[node.shout]",
          '[node.other]\ntype = "terminal.chat"\nnext = ["shout"]\n\n[node.shout]')
    assert any("chat" in p and "other" in p and "terminal" in p for p in _problems(project))


def test_a_chat_is_answered_only_by_its_own_packs_reply(project):
    _write(project, {"flows/both.toml": """
[node.ask]
type = "api.request"
path = "/ask"
port = 8813
next = ["shout"]

[node.chat]
type = "web.chat"
path = "/chat"
port = 8813
next = ["shout"]

[node.shout]
type = "function"
function = "functions/steps.shout"
next = ["ask_reply", "chat_reply"]

[node.ask_reply]
type = "api.response"

[node.chat_reply]
type = "web.reply"
"""})
    live = LiveFlow("both", root=project)
    live.start()
    client = _client(live, 8813)
    assert client.post("/chat", json={"message": "hi"}).json()["output"] == "HI"
    assert client.post("/ask", json={"message": "yo"}).json() == "YO"
