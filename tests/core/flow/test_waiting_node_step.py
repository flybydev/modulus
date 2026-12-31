# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A flow's node step (not an agent) that asks a durable question: the run waits, and when the answer
comes the step runs again from the top, and its asks return the answers already given instead of
asking again. Two asks in one step need two answers.
"""
from pathlib import Path

import pytest

from modulus.core.runs import RunStore
from tests.core.flow.test_waiting import (
    MAIN_FLOW_TOML,
    SINK_PY,
    SINK_TOML,
    SOURCE_PY,
    SOURCE_TOML,
    _outbox,
    _sent,
    _start,
    _wait_for,
    _write,
)

STEP_TOML = """
[node]
name = "approve"
kind = "step"
version = "0.1.0"
description = "Asks for an approval, then a cost centre"
"""

STEP_PY = """
from modulus.core.resources.human import ask_user


def run(input, config, ctx):
    ok = ask_user(f"Approve {input}?", ["approve", "decline"])
    if ok != "approve":
        return f"declined: {ok}"
    centre = ask_user("Which cost centre?")
    return f"approved {input} on {centre}"
"""

FLOW_TOML = """
[flow]
start = "approve"

[node.approve]
type = "approve"
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    _write(tmp_path, {
        "modulus.toml": "[vars]\n",
        "nodes/inbox/node.toml": SOURCE_TOML, "nodes/inbox/node.py": SOURCE_PY,
        "nodes/outbox/node.toml": SINK_TOML, "nodes/outbox/node.py": SINK_PY,
        "nodes/approve/node.toml": STEP_TOML, "nodes/approve/node.py": STEP_PY,
        "flows/paint.toml": FLOW_TOML,
        "flows/main.toml": MAIN_FLOW_TOML,
    })
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _serve(root: Path):
    from fastapi.testclient import TestClient

    from modulus.core.build import build_flows
    from modulus.core.project import load_project
    from modulus.core.serving.deployment import Deployment
    from modulus.core.serving.fastapi_runtime import build_app
    project = load_project(root)
    config = project.flow_service("main")
    flows, _agents, memories = build_flows(project, project.deployment_flows(config))
    deployment = Deployment(config, flows, memories, root=root, vars=project.vars.values)
    return TestClient(build_app(deployment))


def _asks(root, n):
    return _wait_for(lambda: (lambda a: a if len(a) >= n else None)([e for e in _outbox(root) if e["kind"] == "ask"]))


def test_a_node_step_asks_waits_and_carries_on_with_each_answer(project):
    client = _serve(project)
    run_id = _start(client, text="a new drill")
    first = _asks(project, 1)[0]
    assert first["question"] == "Approve a new drill?" and first["choices"] == ["approve", "decline"]
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")

    assert client.post("/hooks/inbox/answer", json={"wait_key": first["wait_key"], "answer": "approve"}).status_code == 200
    second = _asks(project, 2)[1]
    # Run again from the top, the first ask returned its answer and only the second one went out
    assert second["question"] == "Which cost centre?" and second["wait_key"] != first["wait_key"]
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")

    # A restart in between: the answers live in the run, not in memory
    client = _serve(project)
    assert client.post("/hooks/inbox/answer", json={"wait_key": second["wait_key"], "answer": "CC-12"}).status_code == 200
    assert _sent(project)[0]["message"] == "approved a new drill on CC-12"
    assert len([e for e in _outbox(project) if e["kind"] == "ask"]) == 2


def test_a_declined_node_step_finishes_with_the_answer(project):
    client = _serve(project)
    run_id = _start(client, text="a boat")
    first = _asks(project, 1)[0]
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "waiting")
    client.post("/hooks/inbox/answer", json={"wait_key": first["wait_key"], "answer": "decline"})
    assert _sent(project)[0]["message"] == "declined: decline"
