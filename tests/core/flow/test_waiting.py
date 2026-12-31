# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Runs that wait for an answer without running: an agent's ask_user, in a run whose sink can ask,
sends the question through the sink, saves where it was, and ends the run's thread with the run
"waiting". An answer from the run's source (possibly after a restart) carries on from the pending tool
call. Acceptance tests with a project's own source and sink node types and scripted models.
"""
import json
import time
from pathlib import Path

import pytest

from modulus.core.build import build_flows
from modulus.core.project import load_project
from modulus.core.runs import RunStore
from modulus.core.serving.deployment import Deployment
from tests.support.fakes import ScriptedLLM, tool_call

SOURCE_TOML = """
[node]
name = "inbox"
kind = "trigger"
version = "0.1.0"
description = "Takes messages and answers over HTTP"
"""

SOURCE_PY = """
import json


def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def ask(reply_to, question, choices, wait_key, config, ctx):
    _write(ctx, {"kind": "ask", "reply_to": reply_to, "question": question, "choices": choices,
                 "wait_key": wait_key})


def routes(config, ctx):
    def post(request):
        body = request.json()
        return {"accepted": ctx.start_run(body["text"], reply_to={"chat": body["chat"]})}

    def answer(request):
        body = request.json()
        try:
            run_id = ctx.resume_waiting(body["wait_key"], body["answer"])
        except KeyError:
            from modulus.core.nodes import HttpResponse
            return HttpResponse(404, "no such question")
        return {"resumed": run_id}

    def runs(request):
        return {"runs": ctx.runs()}

    return [("POST", "/messages", post), ("POST", "/answer", answer), ("GET", "/runs", runs)]
"""

SINK_TOML = """
[node]
name = "outbox"
kind = "reply"
version = "0.1.0"
description = "Writes what it gets to outbox.jsonl"
"""

SINK_PY = """
import json


def _write(ctx, entry):
    with open(ctx.path("outbox.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\\n")


def send(reply_to, message, config, ctx):
    _write(ctx, {"kind": "send", "reply_to": reply_to, "message": message})

"""

TOOLS_PY = """
from modulus.core.resources.human import ask_user


def ask(question: str) -> str:
    \"\"\"Ask the person who sent the request.\"\"\"
    return ask_user(question, ["blue", "green"])
"""

AGENT_TOML = """
[agent]
llm = "m"
tools = ["ask"]

[provider.local]
type = "ollama"

[llm.m]
provider = "local"
model = "scripted"

[tool.ask]
type = "function"
function = "functions/tools.ask"
"""

FLOW_TOML = """
[flow]
start = "helper"

[node.helper]
agent = "helper"
"""

MAIN_FLOW_TOML = """
[node.inbox]
type = "inbox"
port = 8766
next = ["paint"]

[node.paint]
flow = "paint"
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
        "modulus.toml": "[vars]\n",
        "nodes/inbox/node.toml": SOURCE_TOML, "nodes/inbox/node.py": SOURCE_PY,
        "nodes/outbox/node.toml": SINK_TOML, "nodes/outbox/node.py": SINK_PY,
        "functions/tools.py": TOOLS_PY,
        "agents/helper.toml": AGENT_TOML,
        "flows/paint.toml": FLOW_TOML,
        "flows/main.toml": MAIN_FLOW_TOML,
    })
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _serve(root: Path, *responses):
    """A fresh deployment of the project (as after a restart), its agent scripted with `responses`."""
    from fastapi.testclient import TestClient

    from modulus.core.serving.fastapi_runtime import build_app
    project = load_project(root)
    config = project.flow_service("main")
    flows, agents, memories = build_flows(project, project.deployment_flows(config))
    agents["helper"].llm = ScriptedLLM(*responses)
    deployment = Deployment(config, flows, memories, root=root, vars=project.vars.values)
    return deployment, agents["helper"].llm, TestClient(build_app(deployment))


def _outbox(root: Path) -> list[dict]:
    path = root / "outbox.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _wait_for(check, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def _asked(root):
    return _wait_for(lambda: [e for e in _outbox(root) if e["kind"] == "ask"])


def _sent(root):
    return _wait_for(lambda: [e for e in _outbox(root) if e["kind"] == "send"])


def _start(client, text="paint it", chat="c1") -> str:
    return client.post("/hooks/inbox/messages", json={"text": text, "chat": chat}).json()["accepted"]


def test_a_question_goes_out_through_the_trigger_and_the_run_waits_without_running(project):
    deployment, llm, client = _serve(project, tool_call("ask", question="Which color?"), "Painted it blue")
    run_id = _start(client)
    asked = _asked(project)
    assert asked[0]["question"] == "Which color?" and asked[0]["choices"] == ["blue", "green"]
    assert asked[0]["reply_to"] == {"chat": "c1"} and asked[0]["wait_key"]
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    # Nothing is running for it while it waits, and the model was called once
    _wait_for(lambda: deployment.active_runs() == [])
    assert len(llm.messages) == 1


def test_an_answer_carries_on_from_the_pending_question(project):
    deployment, llm, client = _serve(project, tool_call("ask", question="Which color?"), "Painted it blue")
    run_id = _start(client)
    wait_key = _asked(project)[0]["wait_key"]
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")

    response = client.post("/hooks/inbox/answer", json={"wait_key": wait_key, "answer": "blue"})
    assert response.status_code == 200 and response.json()["resumed"] == run_id
    # The resumed run finishes in the background: on a busy machine (tests in parallel) not straight away
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "done")
    sent = _sent(project)
    assert sent == [{"kind": "send", "reply_to": {"chat": "c1"}, "message": "Painted it blue"}]
    # The model saw the answer as the tool's result, and wasn't asked to start over
    assert len(llm.messages) == 2
    assert "blue" in str(llm.messages[1][-1].content)
    assert RunStore(project, "main").get(run_id).status == "done"


def test_a_waiting_run_survives_a_restart(project):
    first, first_llm, first_client = _serve(project, tool_call("ask", question="Which color?"), "never used")
    run_id = _start(first_client)
    wait_key = _asked(project)[0]["wait_key"]
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")

    # A new process: new deployment, new agents, nothing in memory but what was saved
    second, second_llm, second_client = _serve(project, "Painted it green")
    assert second_client.post("/hooks/inbox/answer", json={"wait_key": wait_key, "answer": "green"}).status_code == 200
    assert _sent(project)[0]["message"] == "Painted it green"
    assert len(first_llm.messages) == 1 and len(second_llm.messages) == 1
    # The restored conversation has the question the agent asked, and the answer as its result
    restored = second_llm.messages[0]
    assert any(getattr(m, "tool_calls", None) for m in restored)
    assert "green" in str(restored[-1].content)


def test_an_unknown_or_already_answered_question_is_refused(project):
    deployment, llm, client = _serve(project, tool_call("ask", question="Which color?"), "Painted it blue")
    run_id = _start(client)
    wait_key = _asked(project)[0]["wait_key"]
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    assert client.post("/hooks/inbox/answer", json={"wait_key": "nope", "answer": "x"}).status_code == 404
    assert client.post("/hooks/inbox/answer", json={"wait_key": wait_key, "answer": "blue"}).status_code == 200
    _sent(project)
    assert client.post("/hooks/inbox/answer", json={"wait_key": wait_key, "answer": "green"}).status_code == 404
    assert len(llm.messages) == 2


def test_waiting_runs_are_listed_but_not_resumed_without_an_answer(project):
    deployment, llm, client = _serve(project, tool_call("ask", question="Which color?"), "Painted it blue")
    run_id = _start(client)
    _asked(project)
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    assert run_id not in [r.id for r in RunStore(project, "main").resumable()]
    listed = client.get("/hooks/inbox/runs").json()["runs"]
    assert any(r["id"] == run_id and r["status"] == "waiting" for r in listed)


def test_without_a_trigger_that_can_ask_the_agent_hears_no_one_is_there(project):
    (project / "nodes/inbox/node.py").write_text(SOURCE_PY.replace("def ask(", "def _not_asking("))
    deployment, llm, client = _serve(project, tool_call("ask", question="Which color?"), "I'll pick blue myself")
    run_id = _start(client)
    assert _sent(project)[0]["message"] == "I'll pick blue myself"
    # The reply is sent before the run is recorded as done
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "done")
    assert len(llm.messages) == 2
