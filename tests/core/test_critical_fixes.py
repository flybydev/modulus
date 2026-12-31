# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for critical concurrency, steering, auth, and input-validation fixes."""
import http.client
import threading
import time

import pytest
from fastapi.testclient import TestClient

from modulus.core.models import DeploymentConfig, FlowConfig, StepConfig
from modulus.core.resources.agent import Agent, Budget
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import steering
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.memory import LocalMemory
from modulus.core.resources.tool import Tool
from modulus.core.serving.deployment import Deployment
from modulus.core.serving.fastapi_runtime import build_app
from modulus.core.serving.live import TOKEN_HEADER
from modulus.editor.server import serve
from tests.support.fakes import FakeEmbedder, ScriptedLLM


def test_budget_charge_is_thread_safe():
    class Slow(float):
        """Takes a moment to add to what was spent, so without a lock another thread's charge comes in between."""
        def __radd__(self, spent):
            time.sleep(0.001)
            return spent + float(self)

    parent = Budget(limit=100.0)
    child = Budget(limit=100.0, parent=parent)

    def worker():
        for _ in range(5):
            child.charge(Slow(1.0))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert round(child.spent, 4) == 40.0
    assert round(parent.spent, 4) == 40.0
    assert child.exceeded() is None


@pytest.mark.parametrize("said", [["actually say done"], []])     # nothing when the queued message is being edited
def test_steer_now_handled_on_final_forced_answer_turn(said):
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
                self.interjections.extend(said)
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


@pytest.mark.parametrize("said", [["stop, do something else"], []])     # nothing when the queued message is being edited
def test_interjecting_while_tools_run_one_at_a_time_skips_the_rest(said):
    """The skipped calls' results used to leave out the tool's name, which raised TypeError."""
    from modulus.core.resources.tool import Function

    pending: list[str] = []
    steer_event = threading.Event()

    def write(text: str) -> str:
        pending.extend(said)
        steer_event.set()
        return f"wrote {text}"

    two = LLMResponse(text="", tool_calls=[ToolCall(id="1", name="write", arguments={"text": "a"}),
                                           ToolCall(id="2", name="write", arguments={"text": "b"})])
    llm = ScriptedLLM(two, "changed course")
    agent = Agent("a", llm, tools={"write": Function("write", write)})

    def drain():
        out = list(pending)
        pending.clear()
        steer_event.clear()
        return out

    with steering(drain, steer_event):
        assert agent.message("go") == "changed course"
    first, second = agent.last_tool_calls[:2]
    assert first.result == "wrote a"
    if said:
        assert second.is_error and "interjected" in second.result
    else:
        assert second.result == "wrote b" and not second.is_error
    # The message comes after the results of the round, once
    after = llm.messages[-1]
    assert [m.content for m in after if m.role == "user"] == ["go", *said]
    assert after[-1].role == ("user" if said else "tool")


def test_a_kept_conversation_with_an_unparsable_load_tools_call_still_runs():
    from modulus.core.resources.llm.messages import Message, ToolResult
    from modulus.core.resources.tool import Function

    agent = Agent("a", ScriptedLLM("ok"), tools={"hi": Function("hi", lambda: "hi")}, deferred_tools=["hi"])
    messages = [Message(role="user", content="earlier"),
                Message(role="assistant", content="", tool_calls=[ToolCall(id="1", name="load_tools", arguments=None)]),
                Message(role="tool", tool_results=[ToolResult("1", "load_tools", "Error: invalid JSON", is_error=True)]),
                Message(role="user", content="now")]
    assert agent._loop(messages, None, 3)[0] == "ok"


def test_routes_answer_a_body_that_isnt_json_and_a_fixed_deployment_with_4xx():
    from modulus.core.serving.live import RELOAD_ROUTE, TEST_ROUTE

    flow = Flow(FlowConfig(name="f", steps={"s": StepConfig(name="s", agent="a")}), {"a": Agent("a", ScriptedLLM("hi"))})
    client = TestClient(build_app(Deployment(DeploymentConfig(name="d", nodes={}), {"f": flow}), token="t"))
    headers = {TOKEN_HEADER: "t"}
    assert client.post(RELOAD_ROUTE, headers=headers).status_code == 409
    assert client.post(TEST_ROUTE, headers=headers, content="not json").status_code == 400


def test_verify_and_run_name_a_flow_that_isnt_there_instead_of_crashing(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import modulus.cli.commands  # noqa: F401
    from modulus.cli.main import app

    (tmp_path / "modulus.toml").write_text("")
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows/broken.toml").write_text("[node.a\n")
    monkeypatch.chdir(tmp_path)
    missing = CliRunner().invoke(app, ["verify", "nope"])
    assert missing.exit_code == 1 and "There is no flow called nope" in missing.output
    broken = CliRunner().invoke(app, ["verify", "broken"])
    assert broken.exit_code == 1 and "There is no flow" not in broken.output and broken.output.strip()
    every = CliRunner().invoke(app, ["run", "--all", "-p", "hi"])
    assert every.exit_code == 1 and "Name the flow" in every.output and not isinstance(every.exception, TypeError)
