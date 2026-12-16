# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Claude through Vertex AI (provider type "anthropic-vertex"): signs in with Google Cloud credentials
rather than an Anthropic key, and reuses the Anthropic adapter. Acceptance tests, with fake clients
and a local stand-in for the Vertex endpoint: no network, no credentials.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace as NS

import anthropic
import pytest

from modulus.core.resources.llm import AnthropicLLM
from modulus.core.resources.llm.messages import Message
from modulus.core.resources.llm.prices import cost, price_for
from modulus.core.resources.registry import get_backend
from modulus.core.resources.tool import ToolSpec


def _reply(text="hi"):
    return NS(content=[NS(type="text", text=text, model_dump=lambda **kw: {"type": "text", "text": text})],
              stop_reason="end_turn", stop_details=None,
              usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeMessages:
    def __init__(self):
        self.requests = []

    def create(self, **request):
        self.requests.append(request)
        return _reply()


@pytest.fixture
def vertex_client(monkeypatch):
    """Replaces the SDK's Vertex client: records how it was made and the requests sent through it."""
    made = {}
    messages = FakeMessages()

    def fake(**kwargs):
        made.update(kwargs)
        return NS(messages=messages, beta=NS(messages=messages))

    monkeypatch.setattr(anthropic, "AnthropicVertex", fake)
    return made, messages


def _provider(params):
    backend = get_backend("anthropic-vertex")
    return backend, backend.provider("", params)


def test_the_provider_type_uses_the_anthropic_adapter_and_needs_no_key():
    backend = get_backend("anthropic-vertex")
    assert backend.llm is AnthropicLLM
    assert backend.requires_api_key is False


def test_the_client_is_made_for_the_project_and_region(vertex_client):
    made, _ = vertex_client
    _, provider = _provider({"project": "modulus-flow-visitor", "region": "us-east5"})
    provider.connect()
    assert made["project_id"] == "modulus-flow-visitor" and made["region"] == "us-east5"


def test_the_region_defaults_to_global(vertex_client):
    made, _ = vertex_client
    _, provider = _provider({"project": "p"})
    provider.connect()
    assert made["region"] == "global"


def test_requests_keep_caching_and_thinking_but_not_server_side_fallbacks(vertex_client):
    # Vertex AI has no server-side fallbacks: sending them would fail every request
    _, messages = vertex_client
    backend, provider = _provider({"project": "p"})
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
        backend, provider = _provider({"project": "p", "region": "global", "access_token": "tok",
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


def _project(tmp_path, provider_block):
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
    root = _project(tmp_path, '[provider.v]\ntype = "anthropic-vertex"\nproject = "modulus-flow-visitor"\n')
    assert verify_project(load_project(root)) == []


def test_a_missing_project_is_reported_when_verifying(tmp_path, monkeypatch):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    for name in ("GOOGLE_CLOUD_PROJECT", "ANTHROPIC_VERTEX_PROJECT_ID", "CLOUDSDK_CORE_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    root = _project(tmp_path, '[provider.v]\ntype = "anthropic-vertex"\n')
    problems = verify_project(load_project(root))
    assert any("'v'" in p and "project" in p for p in problems), problems
