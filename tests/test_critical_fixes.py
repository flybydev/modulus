# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for critical concurrency, steering, auth, and input-validation fixes."""
import http.client
import queue
import threading

from fastapi.testclient import TestClient

from modulus.core.live import TOKEN_HEADER
from modulus.core.models import DeploymentConfig, FlowConfig, NodeConfig, StepConfig
from modulus.core.resources.agent import Agent, Budget
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import steering
from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.memory import LocalMemory
from modulus.core.resources.runtime.fastapi_runtime import build_app
from modulus.core.resources.tool import Tool
from modulus.editor.server import serve
from tests.test_memory import FakeEmbedder, ScriptedLLM


def test_budget_charge_is_thread_safe():
    parent = Budget(limit=100.0)
    child = Budget(limit=100.0, parent=parent)

    def worker():
        for _ in range(500):
            child.charge(0.01)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert round(child.spent, 4) == 40.0
    assert round(parent.spent, 4) == 40.0
    assert child.exceeded() is None


def test_steer_now_handled_on_final_forced_answer_turn():
    class _SteerOnFinalLLM:
        def __init__(self, interjections: list, steer_event: threading.Event):
            self.interjections = interjections
            self.steer_event = steer_event
            self.calls = 0

        def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
            self.calls += 1
            if self.calls == 1:
                return LLMResponse(text="", tool_calls=[ToolCall(id="c1", name="noop", arguments={})])
            if self.calls == 2:
                self.interjections.append("actually say done")
                self.steer_event.set()
                if on_delta:
                    on_delta("text", "partial")
                return LLMResponse(text="partial")
            return LLMResponse(text="done")

    class _NoopTool(Tool):
        def __init__(self):
            super().__init__("noop")

        def spec(self):
            from modulus.core.resources.tool import ToolSpec
            return ToolSpec(name="noop", description="noop", parameters={"type": "object", "properties": {}})

        def run(self, **kwargs):
            return "ok"

    pending = []
    steer_event = threading.Event()
    llm = _SteerOnFinalLLM(pending, steer_event)
    agent = Agent("a", llm, tools={"noop": _NoopTool()}, max_iter=1)
    agent.on_event = lambda e: None

    def drain():
        out = list(pending)
        pending.clear()
        steer_event.clear()
        return out

    with steering(drain, steer_event):
        reply = agent.message("start")
    assert reply == "done"
    assert llm.calls == 3


def test_stop_and_memory_routes_require_token_when_configured():
    mem = LocalMemory("notes", FakeEmbedder())
    mem.add("hello world")
    flow = Flow(FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}),
                {"a": Agent("a", ScriptedLLM("hi"))})
    dep = Deployment(
        DeploymentConfig(name="d", nodes={}),
        {"f": flow},
        memories={"a": {"notes": mem}},
    )
    app = build_app(dep, token="secret-token")
    client = TestClient(app)

    assert client.post("/_modulus/deployments/d/stop").status_code == 403
    assert client.post("/_modulus/deployments/d/stop/abc").status_code == 403
    assert client.get("/_modulus/memory").status_code == 403
    assert client.get("/_modulus/memory/a/notes").status_code == 403
    assert client.post("/_modulus/memory/a/notes", json={"text": "x"}).status_code == 403
    assert client.delete("/_modulus/memory/a/notes/nope").status_code == 403

    headers = {TOKEN_HEADER: "secret-token"}
    assert client.post("/_modulus/deployments/d/stop", headers=headers).status_code == 200
    assert client.get("/_modulus/memory", headers=headers).status_code == 200
    assert client.get("/_modulus/memory/a/notes", headers=headers).status_code == 200


def test_editor_server_rejects_bad_content_length_and_json(tmp_path):
    (tmp_path / "modulus.toml").write_text("")
    server = serve(tmp_path, 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/save", body=b"{not-json", headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/save", body=b"", headers={"Content-Length": "abc"})
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/api/save", body=b"", headers={"Content-Length": str(20 * 1024 * 1024)})
        resp = conn.getresponse()
        assert resp.status == 413
        resp.read()
    finally:
        server.shutdown()
        server.server_close()
