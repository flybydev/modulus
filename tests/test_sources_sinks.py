# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Deployment nodes from node types: a source node serves HTTP routes and starts runs in the background,
with a `reply_to` that says where answers go; a sink node gets each run's progress, its answer or its
failure, with that `reply_to`. Acceptance tests with a project's own node types (no packs needed).
"""
import json
import time
from pathlib import Path

import pytest

from modulus.core.live import LiveDeployment
from modulus.core.runs import RunStore

SOURCE_TOML = """
[node]
name = "inbox"
kind = "source"
version = "0.1.0"
description = "Takes messages over HTTP"

[[field]]
key = "token"
kind = "string"
"""

SOURCE_PY = """
def routes(config, ctx):
    def post(request):
        if request.headers.get("x-token") != config["token"]:
            from modulus.core.nodes import HttpResponse
            return HttpResponse(401, "bad token")
        body = request.json()
        run_id = ctx.start_run(body["text"], reply_to={"chat": body["chat"]})
        return {"accepted": run_id}

    def status(request):
        return {"runs": [{"id": r["id"], "status": r["status"], "reply_to": r.get("reply_to")} for r in ctx.runs()]}

    return [("POST", "/messages", post), ("GET", "/status", status)]
"""

SINK_TOML = """
[node]
name = "outbox"
kind = "sink"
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


def progress(reply_to, event, config, ctx):
    if event.get("event") == "step":
        _write(ctx, {"kind": "progress", "reply_to": reply_to, "step": event.get("step")})


def failed(reply_to, error, config, ctx):
    _write(ctx, {"kind": "failed", "reply_to": reply_to, "error": error})
"""

STEPS_PY = """
import time

from modulus.core.reply import current_reply_to


def slow(text, ctx):
    time.sleep(0.8)
    flag = ctx.path("fail-once")
    if text == "fail" and flag.exists():
        flag.unlink()
        raise RuntimeError("asked to fail")
    return text


def who(text, ctx):
    # Steps (and agent tools) can see where the run's answer goes
    return text + " for " + (current_reply_to() or {}).get("chat", "nobody")
"""

FLOW_TOML = """
[flow]
start = "wait"

[step.wait]
type = "function"
function = "functions/steps.slow"
next = ["who"]

[step.who]
type = "function"
function = "functions/steps.who"
next = ["shout"]

[step.shout]
type = "template"
template = "{input}! ({reply_to.chat})"
"""

DEPLOYMENT_TOML = """
[deployment]
port = 8765

[node.inbox]
type = "inbox"
token = "@var:INBOX_TOKEN"

[flow.shout]
input = "inbox"

[node.outbox]
type = "outbox"
input = "shout"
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
        "nodes/inbox/node.toml": SOURCE_TOML, "nodes/inbox/node.py": SOURCE_PY,
        "nodes/outbox/node.toml": SINK_TOML, "nodes/outbox/node.py": SINK_PY,
        "functions/steps.py": STEPS_PY,
        "flows/shout.toml": FLOW_TOML,
        "deployments/main.toml": DEPLOYMENT_TOML,
    })
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def served(project):
    from fastapi.testclient import TestClient

    from modulus.core.resources.runtime import build_app
    live = LiveDeployment("main", root=project)
    deployment = live.start()
    return deployment, TestClient(build_app(live))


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


def _post(client, text, chat="c1", token="abc"):
    return client.post("/hooks/inbox/messages", json={"text": text, "chat": chat}, headers={"x-token": token})


def test_a_source_answers_at_once_and_the_run_goes_on_in_the_background(served, project):
    _, client = served
    started = time.monotonic()
    response = _post(client, "hi")
    assert response.status_code == 200 and response.json()["accepted"]
    # The flow takes at least 0.8s: the route didn't wait for it
    assert time.monotonic() - started < 0.6
    sent = _wait_for(lambda: [e for e in _outbox(project) if e["kind"] == "send"])
    assert sent == [{"kind": "send", "reply_to": {"chat": "c1"}, "message": "hi for c1! (c1)"}]


def test_the_sink_sees_progress_with_the_runs_reply_to(served, project):
    _, client = served
    _post(client, "hi", chat="c7")
    _wait_for(lambda: [e for e in _outbox(project) if e["kind"] == "send"])
    steps = [e["step"] for e in _outbox(project) if e["kind"] == "progress"]
    assert steps[:3] == ["wait", "who", "shout"]
    assert all(e["reply_to"] == {"chat": "c7"} for e in _outbox(project))


def test_source_config_comes_from_the_deployment_file_with_vars_filled_in(served):
    _, client = served
    assert _post(client, "hi", token="wrong").status_code == 401


def test_unknown_routes_under_a_source_are_not_found(served):
    _, client = served
    assert client.get("/hooks/inbox/nothing").status_code == 404


def test_a_failed_run_tells_the_sink_and_resuming_keeps_its_reply_to(served, project):
    deployment, client = served
    (project / "fail-once").write_text("")
    run_id = _post(client, "fail", chat="c9").json()["accepted"]
    failed = _wait_for(lambda: [e for e in _outbox(project) if e["kind"] == "failed"])
    assert failed[0]["reply_to"] == {"chat": "c9"} and "asked to fail" in failed[0]["error"]
    _wait_for(lambda: RunStore(project, "main").get(run_id).status == "failed")
    assert RunStore(project, "main").get(run_id).data["reply_to"] == {"chat": "c9"}

    deployment.resume(run_id)
    sent = _wait_for(lambda: [e for e in _outbox(project) if e["kind"] == "send"])
    assert sent[0]["reply_to"] == {"chat": "c9"} and sent[0]["message"] == "fail for c9! (c9)"


def test_a_source_can_list_runs(served, project):
    _, client = served
    run_id = _post(client, "hi", chat="c2").json()["accepted"]
    _wait_for(lambda: [e for e in _outbox(project) if e["kind"] == "send"])
    runs = client.get("/hooks/inbox/status").json()["runs"]
    assert {"id": run_id, "status": "done", "reply_to": {"chat": "c2"}} in runs


def test_a_deployment_with_a_source_serves_http(served):
    deployment, _ = served
    assert deployment.serves_http


MIXED_TOML = """
[deployment]
port = 8765

[node.inbox]
type = "inbox"
token = "abc"

[api.ask]
path = "/ask"
input = "shout"

[flow.shout]
input = ["inbox", "ask"]

[node.outbox]
type = "outbox"
input = "shout"
"""


def test_the_builtin_nodes_still_work_beside_node_type_nodes(project):
    from fastapi.testclient import TestClient

    from modulus.core.resources.runtime import build_app
    (project / "deployments" / "main.toml").write_text(MIXED_TOML.lstrip("\n"))
    live = LiveDeployment("main", root=project)
    live.start()
    client = TestClient(build_app(live))
    response = client.post("/ask", json={"text": "yo"})
    assert response.status_code == 200 and "yo for nobody!" in response.text


# ----------------------------
# verify
# ----------------------------

def _problems(root: Path) -> list[str]:
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    return verify_project(load_project(root))


def test_a_valid_project_verifies(project):
    assert _problems(project) == []


def test_a_source_node_cant_take_an_input(project):
    text = (project / "deployments/main.toml").read_text().replace('type = "inbox"\n', 'type = "inbox"\ninput = "shout"\n')
    (project / "deployments/main.toml").write_text(text)
    assert any("inbox" in p and "input" in p for p in _problems(project))


def test_a_source_type_without_routes_is_reported(project):
    (project / "nodes/inbox/node.py").write_text("def run(input, config, ctx):\n    return input\n")
    assert any("inbox" in p and "routes" in p for p in _problems(project))


def test_a_sink_type_without_send_is_reported(project):
    (project / "nodes/outbox/node.py").write_text("def progress(reply_to, event, config, ctx):\n    pass\n")
    assert any("outbox" in p and "send" in p for p in _problems(project))


def test_an_unknown_node_type_in_a_deployment_is_reported(project):
    text = (project / "deployments/main.toml").read_text().replace('type = "outbox"', 'type = "nowhere"')
    (project / "deployments/main.toml").write_text(text)
    assert any("nowhere" in p for p in _problems(project))


def test_a_step_node_type_cant_be_a_deployment_node(project):
    text = (project / "deployments/main.toml").read_text().replace('type = "outbox"', 'type = "http"')
    (project / "deployments/main.toml").write_text(text)
    assert any("http" in p and ("source" in p or "sink" in p) for p in _problems(project))
