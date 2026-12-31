# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""OpenTelemetry traces of runs, sent as OTLP/HTTP JSON (modulus.core.telemetry)."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from modulus.core import telemetry
from modulus.core.models import FlowConfig, StepConfig
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow
from modulus.core.resources.llm.messages import LLMResponse
from modulus.core.resources.tool import Function
from tests.support.fakes import ScriptedLLM, tool_call


class Collector:
    """A local OTLP/HTTP endpoint that keeps what it's sent."""

    def __init__(self):
        self.batches: list[dict] = []
        self.paths: list[str] = []
        self.received = threading.Event()
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                collector.paths.append(self.path)
                collector.batches.append({"body": json.loads(body), "key": self.headers.get("x-api-key")})
                self.send_response(200)
                self.end_headers()
                collector.received.set()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"

    def spans(self) -> list[dict]:
        assert self.received.wait(5), "no traces arrived"
        body = self.batches[-1]["body"]
        spans = body["resourceSpans"][0]["scopeSpans"][0]["spans"]
        for span in spans:
            span["attrs"] = {a["key"]: next(iter(a["value"].values())) for a in span["attributes"]}
        return spans


@pytest.fixture
def collector():
    c = Collector()
    yield c
    c.server.shutdown()


class SmallCallsLLM(ScriptedLLM):
    """A scripted model with a name to look for in the trace, whose calls take 120 tokens in and 30 out."""

    def get_model(self):
        return "test-model"

    def chat(self, messages, system=None, tools=None, on_delta=None):
        response = super().chat(messages, system, tools, on_delta)
        response.input_tokens, response.output_tokens = 120, 30
        return response


def test_a_run_becomes_a_trace_of_its_nodes_model_calls_and_tools(collector):
    config = telemetry.settings({"endpoint": collector.endpoint, "headers": {"x-api-key": "k1"}})
    assert config is not None
    agent = Agent("helper", SmallCallsLLM(tool_call("lookup", q="secret question"), "The answer"),
                  tools={"lookup": Function("lookup", lambda q: "found")})
    flow = Flow(FlowConfig("f", steps={"ask": StepConfig("ask", "helper")}), {"helper": agent})
    trace = telemetry.RunTrace(config, "f", "run1", "what is private here?", "s1")
    assert flow.run("what is private here?", on_event=trace.on_event).output == "The answer"
    trace.finish(None, 0.01)
    spans = collector.spans()
    assert collector.paths == ["/v1/traces"] and collector.batches[0]["key"] == "k1"
    by_name = {s["name"]: s for s in spans}
    run, node = by_name["run f"], by_name["node ask"]
    chats = [s for s in spans if s["name"] == "chat test-model"]
    tool = by_name["execute_tool lookup"]
    assert len({s["traceId"] for s in spans}) == 1 and "parentSpanId" not in run
    assert node["parentSpanId"] == run["spanId"]
    assert len(chats) == 2 and all(c["parentSpanId"] == node["spanId"] for c in chats)
    assert tool["parentSpanId"] == node["spanId"] and tool["attrs"]["gen_ai.tool.name"] == "lookup"
    assert chats[0]["attrs"]["gen_ai.usage.input_tokens"] == "120" and chats[0]["kind"] == telemetry.CLIENT
    assert all(int(s["endTimeUnixNano"]) >= int(s["startTimeUnixNano"]) for s in spans)
    assert all(s["status"]["code"] == telemetry.OK for s in spans)
    # Content stays out unless asked for
    assert "private" not in json.dumps(collector.batches) and "secret question" not in json.dumps(collector.batches)


def test_content_is_sent_when_asked_and_a_failed_run_is_an_error(collector):
    config = telemetry.settings({"endpoint": collector.endpoint, "content": True})
    trace = telemetry.RunTrace(config, "f", "run2", "hello there", None)
    trace.on_event({"event": "step", "step": "ask", "agent": "helper", "type": "agent", "round": 1})
    trace.on_event({"event": "tool", "step": "ask", "agent": "helper", "name": "read", "arguments": {"p": "a.py"}})
    trace.finish("TimeoutError: timed out", 0.0)
    spans = {s["name"]: s for s in collector.spans()}
    assert spans["run f"]["attrs"]["modulus.input"] == "hello there"
    assert spans["run f"]["status"] == {"code": telemetry.ERROR, "message": "TimeoutError: timed out"}
    # Spans still open when the run ends are closed with it
    assert "endTimeUnixNano" in spans["execute_tool read"] and "a.py" in spans["execute_tool read"]["attrs"][
        "modulus.tool.arguments"]


def test_two_helpers_of_one_tool_have_a_span_each_with_their_own_calls(collector):
    trace = telemetry.RunTrace(telemetry.settings({"endpoint": collector.endpoint}), "f", "run", "hello", None)
    helpers = [{"step": "explore", "agent": "explorer", "round": 1, "depth": 1, "helper": h} for h in ("h1", "h2")]
    for where in helpers:
        trace.on_event({"event": "step", **where})
    trace.on_event({"event": "tool", **helpers[0], "name": "search", "arguments": "{}"})
    for where in helpers:
        trace.on_event({"event": "step_done", **where})
    first, second, search = trace.spans[1:]
    assert search["parentSpanId"] == first["spanId"]
    assert "endTimeUnixNano" in first and "endTimeUnixNano" in second


def test_a_tool_calls_purpose_is_content(collector):
    for content in (False, True):
        config = telemetry.settings({"endpoint": collector.endpoint, "content": content})
        trace = telemetry.RunTrace(config, "f", "run", "hello", None)
        trace.on_event({"event": "tool", "step": "ask", "agent": "helper", "name": "read", "arguments": "{}",
                        "purpose": "Read the letter"})
        attributes = trace.spans[-1]["attributes"]
        assert attributes.get("modulus.tool.purpose") == ("Read the letter" if content else None)


def test_settings_and_checks(monkeypatch):
    assert telemetry.settings({}) is None and telemetry.settings({"enabled": False, "endpoint": "http://x"}) is None
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318/")
    assert telemetry.settings({"service_name": "app"}) == {
        "endpoint": "http://collector:4318", "headers": {}, "service_name": "app", "content": False}
    assert telemetry.check({"endpoint": "localhost:4318", "colour": 1}) == [
        "[telemetry] has 'colour', which isn't a setting (content, enabled, endpoint, headers, service_name)",
        "[telemetry] endpoint should be an http:// or https:// URL (the collector's OTLP/HTTP port, usually 4318)"]


def test_an_unreachable_collector_warns_once_and_never_fails_the_run(capsys):
    config = telemetry.settings({"endpoint": "http://127.0.0.1:9"})
    assert config is not None
    assert telemetry.send(config, {"resourceSpans": []}) is False
    assert telemetry.send(config, {"resourceSpans": []}) is False
    assert capsys.readouterr().err.count("couldn't send traces") == 1


def test_a_served_flow_sends_each_run_as_a_trace(tmp_path, monkeypatch, collector):
    from modulus.core.serving.live import LiveDeployment

    files = {"modulus.toml": f'[telemetry]\nendpoint = "{collector.endpoint}"\nservice_name = "shop"\n',
             "agents/helper.toml": '[agent]\nllm = "m"\nprompt = "Help."\n\n[provider.p]\ntype = "ollama"\n\n'
                                   '[llm.m]\nprovider = "p"\nmodel = "qwen3:8b"\n',
             "flows/f.toml": '[node.api]\ntype = "api.request"\nport = 8199\nnext = ["helper"]\n\n'
                             '[node.helper]\nagent = "helper"\nnext = ["out"]\n\n[node.out]\ntype = "api.response"\n'}
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    monkeypatch.chdir(tmp_path)
    deployment = LiveDeployment("f", Path(tmp_path)).start()
    for flow in deployment.flows.values():
        for agent in flow.agents.values():
            agent.llm = ScriptedLLM(LLMResponse(text="hi"))
    event = deployment.push("api", "hello")
    assert event.error is None
    spans = collector.spans()
    assert collector.batches[0]["body"]["resourceSpans"][0]["resource"]["attributes"][0]["value"] == {
        "stringValue": "shop"}
    assert any(s["name"] == "node helper" for s in spans) and spans[0]["attrs"]["modulus.run.id"] == event.id
