# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The HTTP side of a deployment (modulus.core.serving.fastapi_runtime): what each route answers, when a request stops, and
which routes need the token. The chat page's static files and the packs' connectors have tests of their own.
"""
import asyncio
import json
import threading
import time

from fastapi.testclient import TestClient

from modulus.core.models import DeploymentConfig, FlowConfig, NodeConfig, StepConfig
from modulus.core.nodes import HttpResponse
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow
from modulus.core.resources.llm.messages import LLMResponse
from modulus.core.resources.memory import LocalMemory
from modulus.core.serving import fastapi_runtime, trial_run
from modulus.core.serving.deployment import Deployment
from modulus.core.serving.fastapi_runtime import build_app
from modulus.core.serving.live import RELOAD_ROUTE, START_ROUTE, TEST_ROUTE, TOKEN_HEADER
from tests.support.fakes import FakeEmbedder, ScriptedLLM
from tests.support.waiting import wait_until


class UntilStoppedLLM(ScriptedLLM):
    """Streams until the request is stopped (its on_delta raises), or 30 seconds at most."""

    def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
        self.messages.append(list(messages))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            time.sleep(0.01)
            if on_delta:
                on_delta("text", "word ")
        return LLMResponse(text="gave up waiting to be stopped")


def _deployment(llm, **ask) -> Deployment:
    """An api node `ask` (with these settings) and a chat page `chat`, both answered by a flow of one agent."""
    flow = Flow(FlowConfig("f", steps={"a": StepConfig("a", agent="a")}), {"a": Agent("a", llm)})
    return Deployment(DeploymentConfig("d", 8080, nodes={
        "ask": NodeConfig("ask", "api", ["f"], ask),
        "chat": NodeConfig("chat", "web", ["f"]),
        "f": NodeConfig("f", "flow", ["ask", "chat"]),
    }), {"f": flow})


# ----------------------------
# What a request is answered
# ----------------------------

def test_a_failed_request_answers_with_the_error_and_the_step():
    def fail():
        raise ConnectionError("model server went away")

    client = TestClient(build_app(_deployment(ScriptedLLM(fail, fail), trace=True)))
    response = client.post("/ask", json={"message": "hi"})
    assert response.status_code == 500
    body = response.json()
    assert body["step"] == "a" and body["flow"] == "f" and "model server went away" in body["error"]
    assert body["trace"][0]["steps"][0]["error"]

    lines = client.post("/chat", json={"message": "hi", "stream": True}).text.splitlines()
    last = json.loads(lines[-1])
    assert last["event"] == "error" and last["step"] == "a" and last["trace"][0]["steps"][0]["step"] == "a"


def test_an_api_node_nothing_leads_back_to_says_so():
    deployment = _deployment(ScriptedLLM("an answer for nobody"))
    deployment.config.nodes["ask"].inputs.clear()
    response = TestClient(build_app(Deployment(deployment.config, deployment.flows))).post("/ask", json={"message": "hi"})
    assert response.status_code == 500 and "Nothing is connected back to 'ask'" in response.json()["detail"]


def test_the_first_page_is_the_chat_unless_an_api_node_has_that_path():
    for path, status in (("/ask", 200), ("/", 405)):
        client = TestClient(build_app(_deployment(ScriptedLLM(), path=path)))
        assert client.get("/").status_code == status, path


def test_what_a_triggers_route_returns_becomes_the_response(monkeypatch):
    # what it returns -> the response's status, body and type
    answers = {
        "text": ("hello", 200, b"hello", "text/plain; charset=utf-8"),
        "object": ({"a": 1}, 200, b'{"a":1}', "application/json"),
        "bytes": (b"\x00\x01", 200, b"\x00\x01", None),
        "nothing": (None, 204, b"", None),
        "full-text": (HttpResponse(401, "bad token"), 401, b"bad token", "text/plain; charset=utf-8"),
        "full-list": (HttpResponse(201, [1]), 201, b"[1]", "application/json"),
        "full-bytes": (HttpResponse(200, b"\x02"), 200, b"\x02", None),
        "full-empty": (HttpResponse(202, None), 202, b"", None),
        "own-header": (HttpResponse(200, "<b>", {"content-type": "text/html"}), 200, b"<b>", "text/html"),
    }
    deployment = _deployment(ScriptedLLM())
    routes = [("GET", f"/{name}", lambda request, result=result: result) for name, (result, *_) in answers.items()]
    monkeypatch.setattr(deployment, "source_routes", lambda node: routes if node == "inbox" else None)
    client = TestClient(build_app(deployment))
    wrong = {}
    for name, (_, *expected) in answers.items():
        got = client.get(f"/hooks/inbox/{name}")
        if [got.status_code, got.content, got.headers.get("content-type")] != expected:
            wrong[name] = (got.status_code, got.content, got.headers)
    assert not wrong
    assert client.post("/hooks/inbox/text").status_code == 404
    assert client.get("/hooks/other/text").status_code == 404


def test_static_files_come_only_from_their_folder(tmp_path, monkeypatch):
    (tmp_path / "static").mkdir()
    (tmp_path / "static/page.js").write_text("ours")
    (tmp_path / "secret.txt").write_text("not ours")
    (tmp_path / "static/link.txt").symlink_to(tmp_path / "secret.txt")
    monkeypatch.setattr(fastapi_runtime, "STATIC_DIR", tmp_path / "static")
    client = TestClient(build_app(_deployment(ScriptedLLM())))
    assert client.get("/_modulus/static/page.js").text == "ours"
    assert client.get("/_modulus/static/link.txt").status_code == 404


# ----------------------------
# Stopping a request
# ----------------------------

def test_requests_can_be_stopped_by_id_and_free_the_deployment():
    # Busy until stopped, however slow the machine is to queue the second request
    deployment = _deployment(UntilStoppedLLM())
    client = TestClient(build_app(deployment))

    # A queued API request (waiting behind the chat below) can be stopped too
    queued = {}
    def ask():
        queued["response"] = client.post("/ask", json={"message": "second"})

    with client.stream("POST", "/chat", json={"message": "first", "stream": True}) as response:
        lines = response.iter_lines()
        run = json.loads(next(lines))
        assert run["event"] == "run"
        # Not fixed sleeps, for a busy machine: the first request is in step a (it reports "run" before it takes
        # the deployment's lock), and only then does the second start, and wait behind it
        def until(check):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                listed = client.get("/_modulus/deployments").json()[0]["runs"]
                if check(listed):
                    break
                time.sleep(0.05)
            return listed
        until(lambda listed: any(r["id"] == run["id"] and r.get("step") == "a" for r in listed))
        waiter = threading.Thread(target=ask)
        waiter.start()
        listed = until(lambda listed: any(r["waiting"] for r in listed))
        assert {r["id"] for r in listed} >= {run["id"]} and any(r["waiting"] for r in listed)
        assert client.post(f"/_modulus/deployments/d/stop/{run['id']}").json() == {"stopped": [run["id"]]}
        events = [json.loads(line) for line in lines if line]
    assert events[-1]["event"] == "stopped" and events[-1]["step"] == "a"

    # The queued request then runs; stop everything that's left
    time.sleep(0.2)
    assert client.post("/_modulus/deployments/d/stop").json()["stopped"]
    waiter.join(5)
    assert queued["response"].status_code == 409 and queued["response"].json()["stopped"]
    assert deployment.runs == {}
    assert client.post("/_modulus/deployments/d/stop/nope").status_code == 404


def test_a_stopped_chat_answers_with_what_it_had_done():
    llm = UntilStoppedLLM()
    deployment = _deployment(llm)
    client = TestClient(build_app(deployment))

    def stop():
        wait_until(lambda: llm.messages, "the model to be called")
        deployment.stop()

    stopper = threading.Thread(target=stop)
    stopper.start()
    response = client.post("/chat", json={"message": "hi"})
    stopper.join(5)
    body = response.json()
    assert response.status_code == 409 and body["stopped"] and body["step"] == "a"
    assert body["trace"] and body["output"] is None


def _leave(app, path: str, body: dict, started, headers: dict | None = None) -> None:
    """Send a request as a server would and have its client go away once `started()`. TestClient can't leave."""
    waiting = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]

    async def receive():
        if waiting:
            return waiting.pop()
        while not started():
            await asyncio.sleep(0.01)
        return {"type": "http.disconnect"}

    async def send(message):
        pass

    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
             "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}
    asyncio.run(asyncio.wait_for(app(scope, receive, send), 20))


def test_a_request_stops_when_its_client_goes_away():
    for path, body in (("/ask", {}), ("/chat", {}), ("/chat", {"stream": True})):
        llm = UntilStoppedLLM()
        deployment = _deployment(llm)
        _leave(build_app(deployment), path, {"message": "hi", **body}, lambda: llm.messages)
        wait_until(lambda: not deployment.runs, f"{path} {body} to stop", timeout=10)


def test_a_test_from_the_editor_stops_when_its_pane_is_closed(monkeypatch):
    started, stopped = threading.Event(), threading.Event()

    def run_test(*_args, cancel, **_more):
        started.set()
        if cancel.wait(10):
            stopped.set()
        return {}

    monkeypatch.setattr(trial_run, "run_test", run_test)
    _leave(build_app(_deployment(ScriptedLLM()), token="t"), TEST_ROUTE, {"kind": "flow"}, started.is_set, {TOKEN_HEADER: "t"})
    assert stopped.wait(5)


# ----------------------------
# The token
# ----------------------------

def test_routes_that_act_or_show_memories_need_the_token():
    memory = LocalMemory("notes", FakeEmbedder())
    memory.add("hello world")
    deployment = Deployment(DeploymentConfig(name="d", nodes={}), {}, memories={"a": {"notes": memory}})
    started = []
    client = TestClient(build_app(deployment, token="secret-token", starter=lambda name: started.append(name) or {"ok": True}))
    # Each with a body the route takes, and what it answers with the token
    routes = [("POST", "/_modulus/deployments/d/stop", {}, 200), ("POST", "/_modulus/deployments/d/stop/abc", {}, 404),
              ("GET", "/_modulus/memory", None, 200), ("GET", "/_modulus/memory/a/notes", None, 200),
              ("POST", "/_modulus/memory/a/notes", {"text": "x"}, 200), ("DELETE", "/_modulus/memory/a/notes/nope", None, 404),
              ("POST", RELOAD_ROUTE, {}, 409), ("POST", TEST_ROUTE, {"kind": "?"}, 200),
              ("POST", START_ROUTE, {"deployment": "other"}, 200)]
    wrong = {}
    for method, path, body, status in routes:
        refused = [client.request(method, path, json=body, headers=headers).status_code
                   for headers in ({}, {TOKEN_HEADER: "a guess"})]
        assert not started
        allowed = client.request(method, path, json=body, headers={TOKEN_HEADER: "secret-token"}).status_code
        if [*refused, allowed] != [403, 403, status]:
            wrong[method, path] = (refused, allowed)
    assert not wrong and started == ["other"]


def test_testing_and_starting_need_a_json_object():
    client = TestClient(build_app(_deployment(ScriptedLLM()), token="t", starter=lambda name: {"ok": True}))
    for route in (TEST_ROUTE, START_ROUTE):
        assert client.post(route, headers={TOKEN_HEADER: "t"}, content="not json").status_code == 400, route
