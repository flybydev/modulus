# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Gemini adapter tests. A fake client stands in for the API, so these run without a key."""
from google.genai import types

from modulus.core.resources.llm import GeminiLLM
from modulus.core.resources.llm.gemini_llm import SKIP_SIGNATURE
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.registry import get_backend
from modulus.core.resources.tool import ToolSpec


def reply(*parts, finish=types.FinishReason.STOP):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=list(parts)), finish_reason=finish)],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=10, candidates_token_count=3,
                                                                  thoughts_token_count=2),
    )


class FakeModels:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def generate_content(self, **request):
        self.requests.append(request)
        return self.responses.pop(0)

    def generate_content_stream(self, **request):
        self.requests.append(request)
        reply = self.responses.pop(0)
        # A whole reply streams as one chunk
        return iter(reply if isinstance(reply, list) else [reply])


class FakeProvider:
    def __init__(self, models):
        self.models = models

    def get_client(self):
        return self


def test_backend_registered():
    backend = get_backend("gemini")
    assert backend.llm is GeminiLLM and backend.embedding is not None and backend.requires_api_key


def test_tool_call_round_trip_keeps_signature():
    models = FakeModels(
        reply(types.Part(function_call=types.FunctionCall(name="add", args={"a": 1, "b": 2}), thought_signature=b"sig")),
        reply(types.Part(text="3")),
    )
    llm = GeminiLLM(FakeProvider(models), "gemini-test", {"max_tokens": 50, "temperature": 0.2})
    spec = ToolSpec(name="add", description="Add", parameters={"type": "object", "properties": {}})

    first = llm.chat([Message(role="user", content="1+2?")], system="Be brief", tools=[spec])
    assert first.stop_reason == "tool_use"
    call = first.tool_calls[0]
    assert call.name == "add" and call.arguments == {"a": 1, "b": 2} and call.signature == b"sig"
    config = models.requests[0]["config"]
    assert config.system_instruction == "Be brief" and config.max_output_tokens == 50 and config.temperature == 0.2
    assert config.tools[0].function_declarations[0].name == "add"
    assert (first.input_tokens, first.output_tokens) == (10, 5)

    history = [Message(role="user", content="1+2?"), first.to_message(),
               Message(role="tool", tool_results=[ToolResult(call.id, "add", "3")])]
    second = llm.chat(history)
    assert second.text == "3" and second.stop_reason == "end_turn"
    user, model, tool = models.requests[1]["contents"]
    assert model.role == "model" and model.parts[0].thought_signature == b"sig"
    # The id was made up locally, so it isn't sent back
    assert model.parts[0].function_call.id is None and tool.parts[0].function_response.id is None
    assert tool.role == "user" and tool.parts[0].function_response.response == {"output": "3"}


def test_unsigned_history_calls_skip_validation():
    contents = GeminiLLM._to_contents([
        Message(role="user", content="hi"),
        Message(role="assistant", tool_calls=[ToolCall("history_0_0", "a", {}), ToolCall("history_0_1", "b", {})]),
        Message(role="tool", tool_results=[ToolResult("history_0_0", "a", "x"), ToolResult("history_0_1", "b", "y", is_error=True)]),
    ])
    assert [p.thought_signature for p in contents[1].parts] == [SKIP_SIGNATURE, None]
    assert contents[1].parts[0].function_call.id == "history_0_0"
    assert contents[2].parts[1].function_response.response == {"error": "y"}


def test_streams_thinking_and_text():
    models = FakeModels([reply(types.Part(text="hmm", thought=True)), reply(types.Part(text="Hel")),
                         reply(types.Part(text="lo"), finish=types.FinishReason.MAX_TOKENS)])
    deltas = []
    response = GeminiLLM(FakeProvider(models), "gemini-test").chat(
        [Message(role="user", content="hi")], on_delta=lambda kind, text: deltas.append((kind, text)))
    assert deltas == [("thinking", "hmm"), ("text", "Hel"), ("text", "lo")]
    assert (response.text, response.thinking, response.stop_reason) == ("Hello", "hmm", "max_tokens")
    assert models.requests[0]["config"].thinking_config.include_thoughts


def test_vertex_uses_application_default_credentials(monkeypatch):
    from google import genai
    from modulus.core.resources.provider import VertexProvider

    seen = {}
    monkeypatch.setattr(genai, "Client", lambda **kwargs: seen.update(kwargs) or "client")
    backend = get_backend("vertex")
    assert backend.llm is GeminiLLM and not backend.requires_api_key
    assert VertexProvider(None, {"project": "p", "location": "global"}).get_client() == "client"
    assert seen["vertexai"] and (seen["project"], seen["location"]) == ("p", "global") and "api_key" not in seen


def test_a_request_that_stalls_before_answering_is_sent_again(monkeypatch):
    import time
    from modulus.core.resources.llm import gemini_llm

    class Stalls(FakeModels):
        def generate_content_stream(self, **request):
            self.requests.append(request)
            if len(self.requests) == 1:
                time.sleep(1)                       # silent for longer than the stall timeout
            return iter([reply(types.Part(text="answered"))])

    models = Stalls()
    llm = GeminiLLM(FakeProvider(models), "gemini-test", {"stall_timeout": 0.2})
    assert llm.chat([Message(role="user", content="hi")]).text == "answered" and len(models.requests) == 2
    config = models.requests[0]["config"]
    # Not through the SDK's timeout (Google would apply it as a deadline for the whole reply)
    assert config.http_options is None and config.thinking_config.include_thoughts


def test_a_request_never_ends_with_a_model_turn():
    contents = GeminiLLM._to_contents([Message(role="user", content="hi"), Message(role="assistant", content="Let me")])
    assert contents[-1].role == "user" and contents[-1].parts[0].text == "Carry on."


def test_a_reply_cut_short_is_carried_on_with_a_user_turn():
    models = FakeModels(reply(types.Part(text="The fix is "), finish=types.FinishReason.CONTINUATION),
                        reply(types.Part(text="in flow.py.")))
    response = GeminiLLM(FakeProvider(models), "gemini-test").chat([Message(role="user", content="where?")])
    assert response.text == "The fix is in flow.py." and response.stop_reason == "end_turn"
    assert models.requests[0]["config"].automatic_continuation is False
    assert [c.role for c in models.requests[1]["contents"]] == ["user", "model", "user"]


def test_function_results_never_share_a_turn_with_text():
    contents = GeminiLLM._to_contents([
        Message(role="user", content="read a.py"),
        Message(role="assistant", tool_calls=[ToolCall("history_1", "read_file", {"path": "a.py"})]),
        Message(role="tool", tool_results=[ToolResult("history_1", "read_file", "x = 1")]),
        Message(role="user", content="The budget is used up: answer now"),
    ])
    assert [(c.role, [bool(p.function_response) for p in c.parts]) for c in contents] == [
        ("user", [False]), ("model", [False]), ("user", [True]), ("user", [False])]


def test_parallel_first_calls_make_one_client(monkeypatch):
    """Agents working in parallel all ask for the client on their first call: only one may be made."""
    import threading
    import time
    from modulus.core.resources.provider import gemini_provider

    made = []

    class Slow:
        def __init__(self, **kwargs):
            time.sleep(0.05)
            made.append(self)

    monkeypatch.setattr(gemini_provider.genai, "Client", Slow)
    provider = gemini_provider.GeminiProvider(api_key="k", params={})
    clients = []
    threads = [threading.Thread(target=lambda: clients.append(provider.get_client())) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(made) == 1 and all(c is made[0] for c in clients)
