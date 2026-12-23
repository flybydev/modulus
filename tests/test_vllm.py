# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Offline tests for the vLLM provider, LLM, and embedding model."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from modulus.core.models.provider import ProviderConfig
from modulus.core.resources.embedding.vllm_embedding import VLLMEmbeddingModel
from modulus.core.resources.llm.messages import Image, Message, ToolCall, ToolResult
from modulus.core.resources.llm.vllm_llm import VLLMLLM
from modulus.core.resources.provider.vllm_provider import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_BASE_URL,
    VLLMProvider,
)
from modulus.core.resources.registry import get_backend
from modulus.core.resources.tool import ToolSpec
from modulus.core.verify.resources import verify_provider


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.closed = False

    def __iter__(self):
        return iter(self._chunks)

    def close(self):
        self.closed = True


class _FakeClient:
    def __init__(self, *, chat_response=None, embedding_response=None):
        self.chat_calls: list[dict] = []
        self.embedding_calls: list[dict] = []
        self._chat_response = chat_response
        self._embedding_response = embedding_response

        completions = SimpleNamespace(create=self._create_chat)
        self.chat = SimpleNamespace(completions=completions)
        self.embeddings = SimpleNamespace(create=self._create_embedding)

    def _create_chat(self, **kwargs):
        self.chat_calls.append(kwargs)
        return self._chat_response

    def _create_embedding(self, **kwargs):
        self.embedding_calls.append(kwargs)
        return self._embedding_response


def _provider_with(client: _FakeClient) -> VLLMProvider:
    provider = VLLMProvider()
    provider._client = client
    return provider


def test_registry_and_verify_vllm_without_api_key():
    backend = get_backend("vllm")
    assert backend.provider is VLLMProvider
    assert backend.llm is VLLMLLM
    assert backend.embedding is VLLMEmbeddingModel
    assert backend.requires_api_key is False
    assert backend.key_env == ("VLLM_API_KEY",)

    cfg = ProviderConfig(name="local", type="vllm", api_key=None, params={"base_url": "http://localhost:8000/v1"})
    errors = list(verify_provider({"local": cfg}, {}))
    assert errors == []


def test_vllm_provider_defaults_and_env(monkeypatch):
    monkeypatch.delenv("VLLM_API_KEY", raising=False)
    captured = {}

    def fake_openai(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace()

    with patch("modulus.core.resources.provider.vllm_provider.OpenAI", side_effect=fake_openai):
        provider = VLLMProvider()
        provider.connect()

    assert captured == {
        "api_key": DEFAULT_VLLM_API_KEY,
        "base_url": DEFAULT_VLLM_BASE_URL,
        "timeout": DEFAULT_TIMEOUT,
        "max_retries": DEFAULT_MAX_RETRIES,
    }

    monkeypatch.setenv("VLLM_API_KEY", "secret-from-env")
    captured.clear()
    with patch("modulus.core.resources.provider.vllm_provider.OpenAI", side_effect=fake_openai):
        provider = VLLMProvider(params={"base_url": "http://gpu-box:8000/v1", "timeout": 30, "max_retries": 0})
        provider.connect()

    assert captured == {
        "api_key": "secret-from-env",
        "base_url": "http://gpu-box:8000/v1",
        "timeout": 30,
        "max_retries": 0,
    }


def test_vllm_llm_non_streaming_text_and_usage():
    usage = SimpleNamespace(
        prompt_tokens=100,
        completion_tokens=25,
        prompt_tokens_details=SimpleNamespace(cached_tokens=40),
    )
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="Hello!", reasoning_content="Greeting.", tool_calls=None),
                finish_reason="stop",
            )
        ],
        usage=usage,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(
        _provider_with(client),
        model="Qwen/Qwen2.5-7B-Instruct",
        params={"temperature": 0.2, "max_tokens": 512, "extra_body": {"repetition_penalty": 1.1}},
    )

    out = llm.chat([Message(role="user", content="Hi")], system="Be brief.", timeout=15)

    assert out.text == "Hello!"
    assert out.thinking == "Greeting."
    assert out.stop_reason == "end_turn"
    assert out.tool_calls == []
    assert out.input_tokens == 100
    assert out.output_tokens == 25
    assert out.cached_input_tokens == 40

    sent = client.chat_calls[0]
    assert sent["model"] == "Qwen/Qwen2.5-7B-Instruct"
    assert sent["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Hi"},
    ]
    assert sent["temperature"] == 0.2
    assert sent["max_tokens"] == 512
    assert sent["extra_body"] == {"repetition_penalty": 1.1}
    assert sent["timeout"] == 15


def test_vllm_llm_non_streaming_tool_calls_and_malformed_json():
    tc_ok = SimpleNamespace(
        id="call_1",
        function=SimpleNamespace(name="add", arguments='{"a": 2, "b": 3}'),
    )
    tc_bad = SimpleNamespace(
        id="call_2",
        function=SimpleNamespace(name="broken", arguments="{not json"),
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[tc_ok, tc_bad]), finish_reason="tool_calls")],
        usage=None,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(_provider_with(client), model="meta-llama/Llama-3.1-8B-Instruct")

    tool = ToolSpec(name="add", description="Add two numbers", parameters={"type": "object", "properties": {}})
    out = llm.chat([Message(role="user", content="2+3")], tools=[tool])

    assert out.stop_reason == "tool_use"
    assert len(out.tool_calls) == 2
    assert out.tool_calls[0] == ToolCall(id="call_1", name="add", arguments={"a": 2, "b": 3}, raw_arguments='{"a": 2, "b": 3}')
    assert out.tool_calls[1] == ToolCall(id="call_2", name="broken", arguments=None, raw_arguments="{not json")
    assert client.chat_calls[0]["tools"] == [
        {"type": "function", "function": {"name": "add", "description": "Add two numbers", "parameters": {"type": "object", "properties": {}}}}
    ]


def test_vllm_llm_message_translation_with_tool_results_and_images():
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Done", tool_calls=None), finish_reason="length")],
        usage=None,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(_provider_with(client), model="test-model")

    img = Image(data=b"pngbytes", media_type="image/png")
    messages = [
        Message(role="user", content="Look"),
        Message(role="assistant", content="", tool_calls=[ToolCall(id="c1", name="snap", arguments={"x": 1})]),
        Message(role="tool", tool_results=[ToolResult(tool_call_id="c1", name="snap", content="ok", images=[img])]),
    ]
    out = llm.chat(messages)
    assert out.stop_reason == "max_tokens"

    sent_msgs = client.chat_calls[0]["messages"]
    assert sent_msgs[1]["role"] == "assistant"
    assert sent_msgs[1]["tool_calls"][0]["function"]["name"] == "snap"
    assert sent_msgs[2]["role"] == "tool"
    assert sent_msgs[2]["tool_call_id"] == "c1"
    # A tool message takes only text in Chat Completions: the images follow in a user turn
    assert sent_msgs[2]["content"] == "ok"
    assert sent_msgs[3]["role"] == "user"
    assert sent_msgs[3]["content"][1]["type"] == "image_url"
    assert sent_msgs[3]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_vllm_llm_streaming_text_thinking_and_tool_calls():
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(reasoning_content="Let me think", content=None, tool_calls=None), finish_reason=None)],
            usage=None,
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="Calling tool", tool_calls=None), finish_reason=None)],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(index=0, id="call_9", function=SimpleNamespace(name="search", arguments='{"q": ')),
                        ],
                    ),
                    finish_reason=None,
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(index=0, id=None, function=SimpleNamespace(name="", arguments='"vllm"}')),
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=None,
        ),
        SimpleNamespace(
            choices=[],
            usage=SimpleNamespace(prompt_tokens=50, completion_tokens=12),
        ),
    ]
    stream = _FakeStream(chunks)
    client = _FakeClient(chat_response=stream)
    llm = VLLMLLM(_provider_with(client), model="deepseek-ai/DeepSeek-R1")

    deltas: list[tuple[str, str]] = []
    out = llm.chat([Message(role="user", content="Find vllm")], on_delta=lambda k, t: deltas.append((k, t)))

    assert stream.closed is True
    assert deltas == [("thinking", "Let me think"), ("text", "Calling tool")]
    assert out.text == "Calling tool"
    assert out.thinking == "Let me think"
    assert out.stop_reason == "tool_use"
    assert out.tool_calls == [ToolCall(id="call_9", name="search", arguments={"q": "vllm"}, raw_arguments='{"q": "vllm"}')]
    assert out.input_tokens == 50
    assert out.output_tokens == 12
    assert client.chat_calls[0]["stream"] is True
    assert client.chat_calls[0]["stream_options"] == {"include_usage": True}


def test_vllm_llm_streaming_closes_on_cancel():
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(delta=SimpleNamespace(content="first", tool_calls=None), finish_reason=None)],
            usage=None,
        ),
    ]
    stream = _FakeStream(chunks)
    client = _FakeClient(chat_response=stream)
    llm = VLLMLLM(_provider_with(client), model="test-model")

    def stop(_kind, _text):
        raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        llm.chat([Message(role="user", content="hi")], on_delta=stop)

    assert stream.closed is True


def test_vllm_embedding_single_and_batch():
    single_resp = SimpleNamespace(data=[SimpleNamespace(embedding=[0.1, 0.2])])
    client = _FakeClient(embedding_response=single_resp)
    emb = VLLMEmbeddingModel(_provider_with(client), model_name="BAAI/bge-small-en-v1.5")

    assert emb.embed("hello") == [0.1, 0.2]
    assert client.embedding_calls[0] == {"model": "BAAI/bge-small-en-v1.5", "input": "hello"}

    batch_resp = SimpleNamespace(data=[SimpleNamespace(embedding=[0.1, 0.2]), SimpleNamespace(embedding=[0.3, 0.4])])
    client._embedding_response = batch_resp
    assert emb.embed_batch(["a", "b"]) == [[0.1, 0.2], [0.3, 0.4]]
    assert client.embedding_calls[1] == {"model": "BAAI/bge-small-en-v1.5", "input": ["a", "b"]}


@pytest.mark.parametrize("effort", ["low", "none"])
def test_vllm_llm_effort_low_or_none_disables_thinking(effort):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop")],
        usage=None,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(
        _provider_with(client),
        model="Qwen/Qwen3-8B",
        params={"effort": effort, "extra_body": {"repetition_penalty": 1.1}},
    )
    llm.chat([Message(role="user", content="Hi")])

    assert client.chat_calls[0]["extra_body"] == {
        "repetition_penalty": 1.1,
        "chat_template_kwargs": {"enable_thinking": False},
    }


@pytest.mark.parametrize("effort", ["medium", "high"])
def test_vllm_llm_effort_medium_or_high_leaves_thinking_on(effort):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop")],
        usage=None,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(_provider_with(client), model="Qwen/Qwen3-8B", params={"effort": effort})
    llm.chat([Message(role="user", content="Hi")])

    assert "extra_body" not in client.chat_calls[0]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"thinking": True, "effort": "low"}, True),
        ({"thinking": False, "effort": "high"}, False),
    ],
)
def test_vllm_llm_explicit_thinking_overrides_effort(params, expected):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop")],
        usage=None,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(_provider_with(client), model="Qwen/Qwen3-8B", params=params)
    llm.chat([Message(role="user", content="Hi")])

    assert client.chat_calls[0]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": expected}}


def _tool_delta(index, name=None, arguments=None, call_id=None):
    function = SimpleNamespace(name=name, arguments=arguments)
    delta = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(index=index, id=call_id, function=function)])
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=None)], usage=None)


def test_vllm_llm_streaming_drops_phantom_call_between_parallel_calls():
    # What vLLM's qwen3_xml parser streams for two read_file calls in one turn: an empty call at index 1
    chunks = [
        _tool_delta(0, name="read_file", call_id="call_a"),
        _tool_delta(0, arguments='{"path": "a.py"}'),
        _tool_delta(1),
        _tool_delta(2, name="read_file", call_id="call_b"),
        _tool_delta(2, arguments='{"path": "b.py"}'),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None, tool_calls=None), finish_reason="tool_calls")], usage=None),
    ]
    client = _FakeClient(chat_response=_FakeStream(chunks))
    llm = VLLMLLM(_provider_with(client), model="qwen3.6-35b-a3b")

    out = llm.chat([Message(role="user", content="read both")], on_delta=lambda kind, text: None)

    assert [(c.name, c.arguments) for c in out.tool_calls] == [("read_file", {"path": "a.py"}), ("read_file", {"path": "b.py"})]


def test_vllm_llm_repairs_repeated_closing_brace_in_arguments():
    chunks = [
        _tool_delta(0, name="read_file", call_id="call_a"),
        _tool_delta(0, arguments='{"path": "core/resources/flow/routing.py"}'),
        _tool_delta(0, arguments="}"),
    ]
    client = _FakeClient(chat_response=_FakeStream(chunks))
    llm = VLLMLLM(_provider_with(client), model="qwen3.6-35b-a3b")

    out = llm.chat([Message(role="user", content="read it")], on_delta=lambda kind, text: None)

    assert out.tool_calls[0].arguments == {"path": "core/resources/flow/routing.py"}


def test_vllm_llm_does_not_repair_arguments_with_trailing_content():
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[
            SimpleNamespace(id="c1", function=SimpleNamespace(name="run", arguments='{"cmd": "ls"} {"cmd": "rm"}')),
        ]), finish_reason="tool_calls")],
        usage=None,
    )
    llm = VLLMLLM(_provider_with(_FakeClient(chat_response=response)), model="qwen3.6-35b-a3b")

    out = llm.chat([Message(role="user", content="go")])

    assert out.tool_calls[0].arguments is None


def test_vllm_llm_never_replays_invalid_json_arguments():
    # vLLM's chat template parses replayed arguments and rejects the whole request ("Extra data") if they aren't JSON
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop")],
        usage=None,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(_provider_with(client), model="qwen3.6-35b-a3b")
    history = [
        Message(role="user", content="read it"),
        Message(role="assistant", content="", tool_calls=[
            ToolCall(id="c1", name="read_file", arguments={"path": "a.py"}, raw_arguments='{"path": "a.py"}}'),
            ToolCall(id="c2", name="read_file", arguments=None, raw_arguments="{not json"),
            ToolCall(id="c3", name="read_file", arguments={"path": "b.py"}, raw_arguments='{"path": "b.py"}'),
        ]),
        Message(role="tool", tool_results=[
            ToolResult("c1", "read_file", "a"), ToolResult("c2", "read_file", "Error: bad arguments", is_error=True),
            ToolResult("c3", "read_file", "b"),
        ]),
    ]

    llm.chat(history)

    sent = [c["function"]["arguments"] for c in client.chat_calls[0]["messages"][1]["tool_calls"]]
    assert sent == ['{"path": "a.py"}', "{}", '{"path": "b.py"}']
    for arguments in sent:
        json.loads(arguments)


@pytest.mark.parametrize(("value", "expected"), [("false", False), ("off", False), ("0", False), ("true", True)])
def test_vllm_llm_thinking_from_vars_string(value, expected):
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop")],
        usage=None,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(_provider_with(client), model="Qwen/Qwen3-8B", params={"thinking": value})
    llm.chat([Message(role="user", content="Hi")])

    assert client.chat_calls[0]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": expected}}


def test_vllm_llm_accepts_raw_newlines_in_arguments_and_replays_them_escaped():
    # Qwen writes file contents with raw newlines inside the JSON string; vLLM rejects them when replayed
    raw = '{"path": "a.py", "content": "line one\nline two"}'
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[
            SimpleNamespace(id="c1", function=SimpleNamespace(name="write_file", arguments=raw)),
        ]), finish_reason="tool_calls")],
        usage=None,
    )
    client = _FakeClient(chat_response=response)
    llm = VLLMLLM(_provider_with(client), model="qwen3.6-35b-a3b")

    call = llm.chat([Message(role="user", content="write it")]).tool_calls[0]
    assert call.arguments == {"path": "a.py", "content": "line one\nline two"}

    llm.chat([Message(role="user", content="write it"), Message(role="assistant", content="", tool_calls=[call]),
              Message(role="tool", tool_results=[ToolResult("c1", "write_file", "ok")])])
    replayed = client.chat_calls[1]["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(replayed) == {"path": "a.py", "content": "line one\nline two"}


def test_a_server_that_refuses_images_gets_the_request_again_without_them():
    import openai

    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="It's a square", tool_calls=None), finish_reason="stop")],
        usage=None,
    )

    class Refusing(_FakeClient):
        def _create_chat(self, **kwargs):
            self.chat_calls.append(kwargs)
            if any(isinstance(m.get("content"), list) for m in kwargs["messages"]):
                import httpx
                raw = httpx.Response(400, request=httpx.Request("POST", "http://localhost:8000/v1/chat/completions"))
                raise openai.BadRequestError("Error code: 400 - unsupported content part", response=raw, body=None)
            return self._chat_response

    client = Refusing(chat_response=response)
    llm = VLLMLLM(_provider_with(client), model="text-only")
    img = Image(data=b"pngbytes", media_type="image/png")
    out = llm.chat([Message(role="user", content="What is it?", images=[img])])
    assert out.text == "It's a square" and len(client.chat_calls) == 2
    assert "image" in str(client.chat_calls[1]["messages"]).lower()      # the note saying it was left out
    assert not llm.accepts_images()
    llm.chat([Message(role="user", content="And this?", images=[img])])
    assert len(client.chat_calls) == 3                                   # no second try needed now
