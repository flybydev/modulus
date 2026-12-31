# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The Anthropic adapter, with fake clients and local stand-ins for the API: no key needed. Also Claude through Vertex AI (provider
type "anthropic-vertex"), which signs in with Google Cloud credentials and reuses the adapter.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS

import anthropic
import pytest

from modulus.core.resources.agent import Agent, _rebuild
from modulus.core.resources.llm import AnthropicLLM
from modulus.core.resources.llm.messages import Message
from modulus.core.resources.llm.prices import cost, price_for
from modulus.core.resources.provider import AnthropicProvider
from modulus.core.resources.registry import get_backend
from modulus.core.resources.tool import Function, ToolSpec


def block(type, **fields):
    return NS(type=type, model_dump=lambda **kw: {"type": type, **fields}, **fields)


def reply(*content, stop="end_turn", usage=None, stop_details=None):
    return NS(content=list(content), stop_reason=stop, stop_details=stop_details,
              usage=usage or NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeMessages:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def create(self, **request):
        self.requests.append(request)
        return self.replies.pop(0)


class FakeProvider:
    first_party = True

    def __init__(self, messages):
        self.client = NS(messages=messages, beta=NS(messages=messages))

    def get_client(self):
        return self.client


def test_cache_ttl_asks_for_an_hour_of_caching():
    llm = AnthropicLLM(FakeProvider(FakeMessages()), "claude-opus-5-6", {"cache_ttl": "1h"})
    request = llm.build_request([Message(role="user", content="hello")], "be brief", None, False, None)
    assert request["cache_control"] == request["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_requests_cache_think_and_fall_back_on_current_models():
    messages = FakeMessages(reply(block("text", text="hi")))
    llm = AnthropicLLM(FakeProvider(messages), "claude-opus-5-5", {"effort": "high"})
    llm.chat([Message(role="user", content="hello")], system="be brief")
    request = messages.requests[0]
    assert request["cache_control"] == {"type": "ephemeral"}
    assert request["system"] == [{"type": "text", "text": "be brief", "cache_control": {"type": "ephemeral"}}]
    assert request["thinking"] == {"type": "adaptive"} and request["output_config"] == {"effort": "high"}
    assert request["fallbacks"] == "default" and request["betas"] == ["server-side-fallback-2026-07-01"]
    assert request["max_tokens"] == 16000

    messages = FakeMessages(reply(block("text", text="hi")))
    AnthropicLLM(FakeProvider(messages), "claude-haiku-5-5", {"thinking": "off"}).chat([Message(role="user", content="x")])
    assert "fallbacks" not in messages.requests[0] and "thinking" not in messages.requests[0]


def test_claude_fable_5_2_asks_for_server_side_fallbacks():
    messages = FakeMessages(reply(block("text", text="hi")))
    AnthropicLLM(FakeProvider(messages), "claude-fable-5-2", {}).chat([Message(role="user", content="x")])
    assert messages.requests[0]["fallbacks"] == "default"


def test_thinking_blocks_go_back_as_they_came_until_history_is_edited():
    thinking = block("thinking", thinking="check the file", signature="sig")
    call = block("tool_use", id="t1", name="look", input={"path": "a.py"})
    messages = FakeMessages(reply(thinking, call, stop="tool_use"), reply(block("text", text="done")))
    llm = AnthropicLLM(FakeProvider(messages), "claude-opus-5-5", {})
    agent = Agent("a", llm, tools={"look": Function("look", lambda path: "contents")})
    assert agent.message("go") == "done"
    replayed = messages.requests[1]["messages"][1]["content"]
    assert replayed[0] == {"type": "thinking", "thinking": "check the file", "signature": "sig"}
    assert replayed[1]["type"] == "tool_use"

    history = [Message(role="user", content="go"), AnthropicLLM._read(reply(thinking, call, stop="tool_use")).to_message()]
    _rebuild(history)
    assert AnthropicLLM._to_messages(history)[1]["content"] == [
        {"type": "tool_use", "id": "t1", "name": "look", "input": {"path": "a.py"}}]


def test_thinking_is_left_out_once_the_tools_or_system_prompt_it_was_written_with_change():
    # Opus 5.6 rejects a thinking block whose tools or system prompt differ from when it was written
    thinking = block("thinking", thinking="plan", signature="sig")
    call = block("tool_use", id="t1", name="look", input={})
    look = ToolSpec("look", "look", {"type": "object", "properties": {}})
    fetch = ToolSpec("fetch", "fetch", {"type": "object", "properties": {}})
    messages = FakeMessages(reply(thinking, call, stop="tool_use"))
    llm = AnthropicLLM(FakeProvider(messages), "claude-opus-5-6", {})
    turn = llm.chat([Message(role="user", content="go")], system="sys", tools=[look]).to_message()
    history = [Message(role="user", content="go"), turn]

    def replayed(system, tools):
        return llm.build_request(history, system, tools, False, None)["messages"][1]["content"]

    assert replayed("sys", [look])[0]["type"] == "thinking"
    assert [b["type"] for b in replayed("sys", [look, fetch])] == ["tool_use"]
    assert [b["type"] for b in replayed("other sys", [look])] == ["tool_use"]


def test_usage_counts_the_whole_prompt_and_its_cached_part():
    usage = NS(input_tokens=100, output_tokens=7, cache_read_input_tokens=9000, cache_creation_input_tokens=900)
    response = AnthropicLLM._read(reply(block("text", text="ok"), usage=usage))
    assert (response.input_tokens, response.cached_input_tokens, response.cache_write_tokens) == (10000, 9000, 900)


def test_refusals_and_cut_off_tool_calls_are_not_acted_on():
    refused = AnthropicLLM._read(reply(stop="refusal", stop_details=NS(category="cyber")))
    assert refused.text == "[The model declined this request (cyber)]" and refused.stop_reason == "refusal"
    cut = AnthropicLLM._read(reply(block("tool_use", id="t", name="w", input={"path": "x"}), stop="max_tokens"))
    assert cut.tool_calls == [] and cut.stop_reason == "max_tokens"


def test_after_a_fallback_mid_reply_only_the_text_before_it_is_kept():
    response = AnthropicLLM._read(reply(
        block("text", text="Let me "), block("thinking", thinking="x", signature="s"),
        block("tool_use", id="old", name="w", input={}),
        block("fallback", **{"from": {"model": "claude-opus-5-5"}, "to": {"model": "claude-opus-5"}}),
        block("text", text="check."), block("tool_use", id="new", name="w", input={}), stop="tool_use"))
    assert [c.id for c in response.tool_calls] == ["new"] and response.text == "Let me check."
    assert [b["type"] for b in response.raw["content"]] == ["text", "text", "tool_use"]


def test_the_sdk_sends_what_the_api_expects():
    """A real SDK client against a local stand-in for the API: the request body and how the reply is read."""
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["path"] = self.path
            seen["headers"] = dict(self.headers)
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps({
                "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                "content": [{"type": "tool_use", "id": "toolu_1", "name": "look", "input": {"path": "a.py"}}],
                "stop_reason": "tool_use", "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 3, "cache_read_input_tokens": 100,
                          "cache_creation_input_tokens": 0}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # A base_url makes it not first-party: no fallbacks, so the plain endpoint
        provider = AnthropicProvider("key", {"base_url": f"http://127.0.0.1:{server.server_port}", "max_retries": 0})
        llm = AnthropicLLM(provider, "claude-opus-5-5", {"max_tokens": 4000})
        spec = ToolSpec(name="look", description="Look", parameters={"type": "object", "properties": {}})
        response = llm.chat([Message(role="user", content="hi")], system="sys", tools=[spec])
    finally:
        server.shutdown()
    body = seen["body"]
    assert seen["path"] == "/v1/messages" and body["cache_control"] == {"type": "ephemeral"}
    assert body["thinking"] == {"type": "adaptive"} and body["tools"][0]["name"] == "look"
    assert "fallbacks" not in body
    assert response.tool_calls[0].arguments == {"path": "a.py"} and response.input_tokens == 112


def test_empty_api_key_falls_back_to_sdk_credentials(monkeypatch):
    """An empty api_key passes None so the SDK resolves ANTHROPIC_API_KEY or `ant auth login`."""
    import anthropic
    seen = {}

    def fake_client(**kwargs):
        seen.update(kwargs)
        return NS()

    monkeypatch.setattr(anthropic, "Anthropic", fake_client)
    AnthropicProvider("", {"profile": "work"}).connect()
    assert seen["api_key"] is None and seen["profile"] == "work"


def test_verify_anthropic_provider_checks_key_and_ant_auth_login(monkeypatch):
    from modulus.cli import setup
    from modulus.cli.commands.verify import verify_provider
    from modulus.core.models.provider import ProviderConfig

    for env in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(env, raising=False)
    resources = {"main": ProviderConfig(name="main", type="anthropic", api_key=None, params={})}

    monkeypatch.setattr(setup, "anthropic_signed_in", lambda: False)
    errors = list(verify_provider(resources, {}))
    assert len(errors) == 1 and "ant auth login" in errors[0]

    monkeypatch.setattr(setup, "anthropic_signed_in", lambda: True)
    assert list(verify_provider(resources, {})) == []


def test_each_model_call_records_when_it_started_its_prompt_key_and_a_fallback_model():
    call = block("tool_use", id="t1", name="look", input={"path": "a.py"})
    first = reply(call, stop="tool_use")
    first.model = "claude-opus-5-5"
    second = reply(block("text", text="done"))
    # A server-side fallback answered the second call
    second.model = "claude-opus-5"
    messages = FakeMessages(first, second)
    agent = Agent("a", AnthropicLLM(FakeProvider(messages), "claude-opus-5-5", {}),
                  tools={"look": Function("look", lambda path: "contents")})
    assert agent.message("go") == "done"
    one, two = agent.last_turns
    assert one["at"] <= two["at"] and one["prompt"] == two["prompt"] and len(one["prompt"]) == 12
    assert "served_by" not in one and two["served_by"] == "claude-opus-5"


def _vertex_reply(text="hi"):
    return NS(content=[NS(type="text", text=text, model_dump=lambda **kw: {"type": "text", "text": text})],
              stop_reason="end_turn", stop_details=None,
              usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeVertexMessages:
    def __init__(self):
        self.requests = []

    def create(self, **request):
        self.requests.append(request)
        return _vertex_reply()


@pytest.fixture
def vertex_client(monkeypatch):
    """Replaces the SDK's Vertex client: records how it was made and the requests sent through it."""
    made = {}
    messages = FakeVertexMessages()

    def fake(**kwargs):
        made.update(kwargs)
        return NS(messages=messages, beta=NS(messages=messages))

    monkeypatch.setattr(anthropic, "AnthropicVertex", fake)
    return made, messages


def _vertex_provider(params):
    backend = get_backend("anthropic-vertex")
    return backend, backend.provider("", params)


def test_the_provider_type_uses_the_anthropic_adapter_and_needs_no_key():
    backend = get_backend("anthropic-vertex")
    assert backend.llm is AnthropicLLM
    assert backend.requires_api_key is False


def test_the_client_is_made_for_the_project_and_region(vertex_client):
    made, _ = vertex_client
    _, provider = _vertex_provider({"project": "modulus-flow-visitor", "region": "us-east5"})
    provider.connect()
    assert made["project_id"] == "modulus-flow-visitor" and made["region"] == "us-east5"
    _, provider = _vertex_provider({"project": "p"})
    provider.connect()
    assert made["region"] == "global"       # when none is set


def test_requests_keep_caching_and_thinking_but_not_server_side_fallbacks(vertex_client):
    # Vertex AI has no server-side fallbacks: sending them would fail every request
    _, messages = vertex_client
    backend, provider = _vertex_provider({"project": "p"})
    provider.connect()
    llm = backend.llm(provider, "claude-opus-5-5", {"effort": "high"})
    llm.chat([Message(role="user", content="hello")], system="be brief")
    request = messages.requests[0]
    assert request["model"] == "claude-opus-5-5"
    assert request["cache_control"] == {"type": "ephemeral"}
    assert request["thinking"] == {"type": "adaptive"} and request["output_config"] == {"effort": "high"}
    assert "fallbacks" not in request
    assert not any("fallback" in b for b in request.get("betas", []))


def test_the_sdk_calls_the_vertex_endpoint_for_the_project_region_and_model():
    """A real SDK Vertex client against a local stand-in: where the request goes and how the reply is read."""
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen["path"] = self.path
            seen["headers"] = {k.lower(): v for k, v in self.headers.items()}
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps({
                "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": "hello from vertex"}],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 12, "output_tokens": 3, "cache_read_input_tokens": 0,
                          "cache_creation_input_tokens": 0}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # access_token skips Application Default Credentials, so no Google sign-in is needed here
        backend, provider = _vertex_provider({"project": "p", "region": "global", "access_token": "tok",
                                       "base_url": f"http://127.0.0.1:{server.server_port}", "max_retries": 0})
        llm = backend.llm(provider, "claude-opus-5-5", {"max_tokens": 4000})
        spec = ToolSpec(name="look", description="Look", parameters={"type": "object", "properties": {}})
        response = llm.chat([Message(role="user", content="hi")], system="sys", tools=[spec])
    finally:
        server.shutdown()
    assert "/projects/p/locations/global/" in seen["path"] and "claude-opus-5-5" in seen["path"]
    assert seen["headers"].get("authorization") == "Bearer tok"
    assert seen["body"]["tools"][0]["name"] == "look"
    assert "fallbacks" not in seen["body"]
    assert response.text == "hello from vertex" and response.input_tokens == 12


def test_requests_through_vertex_are_priced():
    price = price_for("claude-sonnet-5-5", {})
    assert price is not None
    assert cost(price, 1_000_000, 0) > 0


def _vertex_project(tmp_path, provider_block):
    (tmp_path / "modulus.toml").write_text("[vars]\n")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.toml").write_text(
        '[agent]\nllm = "claude"\n\n' + provider_block +
        '\n[llm.claude]\nprovider = "v"\nmodel = "claude-sonnet-5-5"\n')
    return tmp_path


def test_a_project_using_it_verifies_without_an_anthropic_key(tmp_path, monkeypatch):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    root = _vertex_project(tmp_path, '[provider.v]\ntype = "anthropic-vertex"\nproject = "modulus-flow-visitor"\n')
    assert verify_project(load_project(root)) == []


def test_a_missing_project_is_reported_when_verifying(tmp_path, monkeypatch):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    for name in ("GOOGLE_CLOUD_PROJECT", "ANTHROPIC_VERTEX_PROJECT_ID", "CLOUDSDK_CORE_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    root = _vertex_project(tmp_path, '[provider.v]\ntype = "anthropic-vertex"\n')
    problems = verify_project(load_project(root))
    assert any("'v'" in p and "project" in p for p in problems), problems
