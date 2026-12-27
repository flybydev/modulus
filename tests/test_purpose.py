# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Readable progress: the `purpose` every tool call can carry (offered to the model, taken out before the tool runs,
shown to the person), and the status line that says what the agent is doing now.
"""
import io
import json
import time
from itertools import product
from types import SimpleNamespace

import pytest
from google.genai import types as genai_types
from hypothesis import given
from hypothesis import strategies as st
from rich.cells import cell_len
from rich.console import Console

from modulus.core.resources.agent import Agent, AgentTool
from modulus.core.resources.human import Waiting, unattended
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.resources.llm.anthropic_llm import AnthropicLLM
from modulus.core.resources.llm.gemini_llm import GeminiLLM
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.llm.ollama_llm import OllamaLLM
from modulus.core.resources.llm.openai_llm import OpenAILLM
from modulus.core.resources.llm.vllm_llm import VLLMLLM
from modulus.core.resources.mcp import MCPTool
from modulus.core.resources.memory.conversation import LocalConversationMemory
from modulus.core.resources.runtime.terminal import Activity, activity
from modulus.core.resources.tool import (
    PURPOSE_CHARS,
    Function,
    Tool,
    ToolSpec,
    split_purpose,
    validate_arguments,
    with_purpose,
)
from tests.fakes import ScriptedLLM, tool_call

WHY = "See what the last commit changed"


class SeesTools(ScriptedLLM):
    """A scripted model that keeps the tool specs each call was sent with."""

    def chat(self, messages, system=None, tools=None, on_delta=None):
        self.tools = [*getattr(self, "tools", []), {t.name: t.parameters for t in tools or []}]
        return super().chat(messages, system, tools, on_delta)


def looker(ran, read_only=False, name="look"):
    def look(path: str, depth: int = 1) -> str:
        """Look at a file."""
        ran.append({"path": path, "depth": depth})
        return f"looked at {path}"
    look._tool_read_only = read_only  # type: ignore[attr-defined]
    return Function(name, look)


class FakeServer:
    def __init__(self):
        self.received = []

    def call(self, name, arguments):
        self.received.append((name, arguments))
        return "ok"


def run(llm, tools, **settings):
    """The agent after one request, and the events it sent."""
    agent = Agent("a", llm, tools=tools, **settings)
    events = []
    agent.on_event = events.append
    agent.message("go")
    return agent, events


def tool_events(events):
    return [e for e in events if e["event"] == "tool"]


# ---------- the schema ----------

def test_every_kind_of_tool_is_offered_with_an_optional_purpose():
    strict = {"name": "find", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}},
                                              "required": ["q"], "additionalProperties": False}}
    helper = AgentTool("explore", "explorer")
    mcp = MCPTool("srv_find", FakeServer(), strict)  # type: ignore[arg-type]
    bare = MCPTool("srv_bare", FakeServer(), {"name": "bare"})  # type: ignore[arg-type]
    tools = {"look": looker([]), "explore": helper, "srv_find": mcp, "srv_bare": bare,
             "later": looker([], name="later")}
    llm = SeesTools(tool_call("load_tools", names=["later"]), "done")
    run(llm, tools, deferred_tools=["later"])
    first, second = llm.tools
    assert set(first) == {"look", "explore", "srv_find", "srv_bare", "load_tools"} and "later" in second
    for name, schema in second.items():
        assert schema["properties"]["purpose"]["type"] == "string", name
        assert "purpose" not in schema.get("required", []), name
    # The same from call to call, so a provider's prompt cache holds
    assert json.dumps(first) == json.dumps({k: v for k, v in second.items() if k != "later"})
    # The tools' own specs, and the server's schema, stay as they were
    assert "purpose" not in strict["inputSchema"]["properties"]
    assert all("purpose" not in t.spec().parameters["properties"] for t in tools.values())


def test_a_tool_with_its_own_purpose_parameter_keeps_it():
    got = []

    def book(purpose: str) -> str:
        """Book a room."""
        got.append(purpose)
        return "booked"
    tool = Function("book", book)
    assert with_purpose(tool.spec()) is tool.spec()
    agent, events = run(ScriptedLLM(tool_call("book", purpose="Interview"), "done"), {"book": tool})
    assert got == ["Interview"]
    [event] = tool_events(events)
    assert "purpose" not in event and json.loads(event["arguments"]) == {"purpose": "Interview"}
    assert agent.last_tool_calls[0].arguments == {"purpose": "Interview"}


# ---------- taking it out ----------

@pytest.mark.parametrize("together", [False, True])
def test_the_function_never_gets_the_purpose_and_the_event_carries_it(together):
    ran = []
    calls = [ToolCall(str(n), "look", {"path": f"{n}.py", "purpose": f"{WHY} {n}"}) for n in range(2 if together else 1)]
    agent, events = run(ScriptedLLM(LLMResponse("", tool_calls=calls), "done"), {"look": looker(ran, together)})
    assert sorted(r["path"] for r in ran) == [f"{n}.py" for n in range(len(calls))]
    for n, event in enumerate(tool_events(events)):
        assert event["purpose"] == f"{WHY} {n}" and json.loads(event["arguments"]) == {"path": f"{n}.py"}
    for n, record in enumerate(agent.last_tool_calls):
        assert record.arguments == {"path": f"{n}.py"} and record.purpose == f"{WHY} {n}"
        assert record.to_trace() == {"name": "look", "arguments": {"path": f"{n}.py"}, "is_error": False,
                                     "result": f"looked at {n}.py", "purpose": f"{WHY} {n}"}
    # The conversation keeps the call as the model wrote it
    sent = agent.llm.messages[1][-2].tool_calls[0]  # type: ignore[attr-defined]
    assert sent.arguments == {"path": "0.py", "purpose": f"{WHY} 0"}


def test_an_mcp_server_never_gets_the_purpose():
    server = FakeServer()
    tool = MCPTool("srv_find", server, {"name": "find"})  # type: ignore[arg-type]
    _, events = run(ScriptedLLM(tool_call("srv_find", q="x", purpose=WHY), "done"), {"srv_find": tool})
    assert server.received == [("find", {"q": "x"})]
    assert tool_events(events)[0]["purpose"] == WHY


def test_an_agent_tool_takes_a_purpose_and_its_helpers_calls_carry_theirs():
    ran = []
    helper = AgentTool("explore", "explorer")
    helper.agent = Agent("explorer", ScriptedLLM(tool_call("look", path="a.py", purpose="Read the parser"), "found"),
                         tools={"look": looker(ran)})
    lead, events = run(ScriptedLLM(tool_call("explore", task="find it", purpose="Find the parser"), "done"),
                       {"explore": helper})
    assert [(e["name"], e["purpose"]) for e in tool_events(events)] == [
        ("explore", "Find the parser"), ("look", "Read the parser")]
    assert lead.last_tool_calls[0].result == "found" and ran == [{"path": "a.py", "depth": 1}]
    assert lead.last_subagents[0]["tool_calls"][0]["purpose"] == "Read the parser"


@pytest.mark.parametrize("given_purpose, shown", [
    (None, None), (7, None), (["x"], None), ("", None), (" \n ", None), ("\u200b \u200b", None),
    ("two\nlines\x1b[31m", "two lines[31m"), ("x" * 500, "x" * (PURPOSE_CHARS - 1) + "…")])
def test_a_purpose_of_the_wrong_type_or_too_long_doesnt_fail_the_call(given_purpose, shown):
    ran = []
    agent, events = run(ScriptedLLM(tool_call("look", path="a.py", purpose=given_purpose), "done"),
                        {"look": looker(ran)})
    assert ran == [{"path": "a.py", "depth": 1}] and not agent.last_tool_calls[0].is_error
    assert tool_events(events)[0].get("purpose") == shown


def test_a_call_without_a_purpose_is_as_before():
    agent, events = run(ScriptedLLM(tool_call("look", path="a.py"), "done"), {"look": looker([])})
    assert tool_events(events) == [{"event": "tool", "name": "look", "arguments": '{"path": "a.py"}'}]
    assert "purpose" not in agent.last_tool_calls[0].to_trace()


json_values = st.recursive(st.none() | st.booleans() | st.integers() | st.text(), lambda v: st.lists(v, max_size=3))


@given(st.dictionaries(st.text().filter(lambda k: k != "purpose"), json_values), json_values)
def test_splitting_always_gives_back_the_tools_own_arguments(arguments, purpose):
    own, shown = split_purpose({**arguments, "purpose": purpose}, ToolSpec("t", ""))
    assert own == arguments
    assert shown is None or (0 < len(shown) <= PURPOSE_CHARS and shown.isprintable() and shown == shown.strip())


def test_hooks_never_get_the_purpose():
    seen = []
    hooks = SimpleNamespace(
        first_start=lambda sid: False,
        run=lambda event, payload, *rest: (seen.append((event, payload)), SimpleNamespace(outcomes=[], notes=[]))[1])
    run(ScriptedLLM(tool_call("look", path="a.py", purpose=WHY), "done"), {"look": looker([])}, hooks=hooks)
    assert [(event, payload["arguments"]) for event, payload in seen if "tool" in event] == [
        ("pre_tool", {"path": "a.py"}), ("post_tool", {"path": "a.py"})]


def test_the_same_call_for_other_reasons_still_counts_as_repeated():
    calls = [tool_call("look", path="a.py", purpose=f"Reason {n}") for n in range(3)]
    agent, _ = run(ScriptedLLM(*calls, "done"), {"look": looker([])}, max_iter=5)
    assert any("3 times with the same result" in w for w in agent.last_warnings)


def test_a_later_request_replays_the_purposes_with_the_calls():
    memory = LocalConversationMemory("chat")
    llm = ScriptedLLM(tool_call("look", path="a.py", purpose=WHY), "done", "again")
    agent = Agent("a", llm, tools={"look": looker([])}, memories=[memory])
    agent.message("one", session_id="s")
    agent.message("two", session_id="s")
    replayed = next(m for m in llm.messages[-1] if m.tool_calls)
    assert replayed.tool_calls[0].arguments == {"path": "a.py", "purpose": WHY}


def test_calls_after_a_question_that_waited_run_without_their_purpose():
    ran, answers = [], {}
    saved = {}
    checkpoint = SimpleNamespace(load=lambda: json.loads(json.dumps(saved)) if saved else None,
                                 save=lambda state: (saved.clear(), saved.update(state)),
                                 record=SimpleNamespace(data={"wait_answers": answers}))

    def ask() -> str:
        raise Waiting("k1", "ok?")
    calls = [ToolCall("1", "ask", {"purpose": "Check with the person"}),
             ToolCall("2", "look", {"path": "a.py", "purpose": WHY})]
    tools = {"ask": Function("ask", ask, "Ask"), "look": looker(ran)}
    with pytest.raises(Waiting):
        Agent("a", ScriptedLLM(LLMResponse("", tool_calls=calls)), tools=tools).message("go", checkpoint=checkpoint)
    answers["k1"] = "yes"
    second = Agent("a", ScriptedLLM("done"), tools=tools)
    assert second.message("go", checkpoint=checkpoint) == "done"
    assert ran == [{"path": "a.py", "depth": 1}]
    assert [(r.arguments, r.purpose, r.result) for r in second.last_tool_calls] == [
        ({}, "Check with the person", "yes"), ({"path": "a.py"}, WHY, "looked at a.py")]


# ---------- every model backend (claude_code: tests/test_claude_code.py) ----------

class Whole:
    """An adapter asked for whole replies, so its fake client needs no stream."""

    def __init__(self, llm):
        self.llm = llm

    def get_model(self):
        return self.llm.get_model()

    def chat(self, messages, system=None, tools=None, on_delta=None):
        return self.llm.chat(messages, system=system, tools=tools)


def answers_in_turn(requests, *replies):
    queue = list(replies)

    def create(**kwargs):
        requests.append(kwargs)
        return queue.pop(0)
    return create


def _openai(requests, arguments):
    call = SimpleNamespace(type="function_call", call_id="c1", name="look", arguments=json.dumps(arguments))
    common = {"status": "completed", "incomplete_details": None, "usage": None}
    create = answers_in_turn(requests, SimpleNamespace(output=[call], output_text="", **common),
                             SimpleNamespace(output=[], output_text="done", **common))
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    return OpenAILLM(SimpleNamespace(get_client=lambda: client), "gpt-5.4"), lambda r: r["tools"][0]["parameters"]


def _anthropic(requests, arguments):
    def reply(stop, **block):
        return SimpleNamespace(content=[SimpleNamespace(**block, model_dump=lambda **_: dict(block))], stop_reason=stop,
                               stop_details=None, model="claude-sonnet-4-6", usage=SimpleNamespace(
                                   input_tokens=1, output_tokens=1, cache_read_input_tokens=0,
                                   cache_creation_input_tokens=0))
    api = SimpleNamespace(create=answers_in_turn(
        requests, reply("tool_use", type="tool_use", id="c1", name="look", input=arguments),
        reply("end_turn", type="text", text="done")))
    client = SimpleNamespace(messages=api, beta=SimpleNamespace(messages=api))
    return (AnthropicLLM(SimpleNamespace(get_client=lambda: client), "claude-sonnet-4-6"),
            lambda r: r["tools"][0]["input_schema"])


def _gemini(requests, arguments):
    def reply(part):
        return iter([genai_types.GenerateContentResponse(candidates=[genai_types.Candidate(
            content=genai_types.Content(role="model", parts=[part]), finish_reason=genai_types.FinishReason.STOP)])])
    create = answers_in_turn(
        requests, reply(genai_types.Part(function_call=genai_types.FunctionCall(id="c1", name="look", args=arguments))),
        reply(genai_types.Part(text="done")))
    client = SimpleNamespace(models=SimpleNamespace(generate_content_stream=create))
    return (GeminiLLM(SimpleNamespace(get_client=lambda: client), "gemini-2.5-pro"),
            lambda r: r["config"].tools[0].function_declarations[0].parameters_json_schema)


def _ollama(requests, arguments):
    def reply(text, calls):
        return SimpleNamespace(message=SimpleNamespace(role="assistant", content=text, thinking="", tool_calls=calls),
                               done_reason="stop", prompt_eval_count=1, eval_count=1)
    chat = answers_in_turn(requests, reply("", [SimpleNamespace(function=SimpleNamespace(name="look", arguments=arguments))]),
                           reply("done", None))
    client = SimpleNamespace(chat=chat)
    return (OllamaLLM(SimpleNamespace(get_client=lambda timeout=None, own=False: client), "qwen3:8b"),
            lambda r: r["tools"][0]["function"]["parameters"])


def _vllm(requests, arguments):
    def reply(text, calls, finish):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=calls),
                                                        finish_reason=finish)], usage=None)
    call = SimpleNamespace(id="c1", function=SimpleNamespace(name="look", arguments=json.dumps(arguments)))
    create = answers_in_turn(requests, reply(None, [call], "tool_calls"), reply("done", None, "stop"))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return VLLMLLM(SimpleNamespace(get_client=lambda: client), "m"), lambda r: r["tools"][0]["function"]["parameters"]


@pytest.mark.parametrize("purpose", [WHY, None])
@pytest.mark.parametrize("backend", [_openai, _anthropic, _gemini, _ollama, _vllm])
def test_each_backend_offers_the_purpose_and_runs_the_tool_without_it(backend, purpose):
    requests, ran = [], []
    llm, schema = backend(requests, {"path": "a.py", **({"purpose": purpose} if purpose else {})})
    agent, events = run(Whole(llm), {"look": looker(ran)})
    sent = schema(requests[0])
    assert sent["properties"]["purpose"]["type"] == "string" and sent["required"] == ["path"]
    assert ran == [{"path": "a.py", "depth": 1}] and agent.last_tool_calls[0].result == "looked at a.py"
    [event] = tool_events(events)
    assert event.get("purpose") == purpose and json.loads(event["arguments"]) == {"path": "a.py"}
    assert len(requests) == 2


PATH = {"path": {"type": "string", "description": "The file"}}
# A tool's own parameters, and the arguments of a call to it
SCHEMAS = {
    "normal": ({"type": "object", "properties": PATH, "required": ["path"]}, {"path": "a.py"}),
    "closed": ({"type": "object", "properties": PATH, "required": ["path"], "additionalProperties": False},
               {"path": "a.py"}),
    "empty": ({}, {}),
}


class Raw(Tool):
    """A tool with exactly the parameters it's given, which checks its arguments against them."""

    def __init__(self, parameters):
        super().__init__("look")
        self.parameters = parameters
        self.ran = []

    def spec(self):
        return ToolSpec(self.name, "Look", self.parameters)

    def run(self, arguments):
        self.ran.append(validate_arguments(arguments, self.parameters))
        return "looked"


def check_offered(sent, own):
    """What a backend was sent for a tool: a valid object schema with the tool's own parameters and `purpose`."""
    assert sent["type"] == "object"
    assert set(sent["properties"]) == {*own.get("properties", {}), "purpose"}
    assert sent["properties"]["purpose"]["type"] == "string"
    assert sent.get("required", []) == own.get("required", [])
    assert sent.get("additionalProperties") == own.get("additionalProperties")
    # Nothing at the top that Gemini's subset of JSON Schema doesn't have
    assert set(sent) <= {"type", "properties", "required", "additionalProperties"}


@pytest.mark.parametrize("purpose", [WHY, None])
@pytest.mark.parametrize("kind", SCHEMAS)
@pytest.mark.parametrize("backend", [_openai, _anthropic, _gemini, _ollama, _vllm])
def test_each_backend_gets_a_valid_schema_whatever_the_tools_own(backend, kind, purpose):
    own, arguments = SCHEMAS[kind]
    before = json.dumps(own)
    requests, tool = [], Raw(own)
    llm, schema = backend(requests, {**arguments, **({"purpose": purpose} if purpose else {})})
    agent, events = run(Whole(llm), {"look": tool})
    check_offered(schema(requests[0]), own)
    if backend is _openai:
        # Strict mode would need every property in `required`
        assert requests[0]["tools"][0]["strict"] is False
    assert tool.ran == [arguments] and agent.last_tool_calls[0].result == "looked"
    assert tool_events(events)[0].get("purpose") == purpose and json.dumps(own) == before


# ---------- the terminal chat ----------

class Screen:
    """An Activity on a console of a fixed width, with a clock the test moves."""

    def __init__(self, monkeypatch, width=100):
        self.now = 1000.0
        monkeypatch.setattr(activity, "time", SimpleNamespace(monotonic=lambda: self.now, strftime=time.strftime))
        self.out = io.StringIO()
        self.console = Console(file=self.out, width=width, color_system=None)
        self.activity = Activity(self.console)
        self.event("step", agent="code")

    def event(self, event, **fields):
        self.activity.on_event({"event": event, "flow": "f", "step": "lead", **fields})

    def printed(self):
        text = self.out.getvalue()
        self.out.seek(0)
        self.out.truncate()
        return text

    def status(self):
        """The status as drawn: what it's doing, then the request's totals."""
        self.printed()
        self.console.print(self.activity)
        lines = self.printed().splitlines()
        at = next(i for i, line in enumerate(lines) if line[2:].startswith("code"))
        return lines[at][2:].rstrip(), lines[at + 1].strip()


GIT_SHOW = json.dumps({"command": "cd /x && git show --stat"})


def test_the_chat_shows_the_purpose_with_the_call_after_it(monkeypatch):
    screen = Screen(monkeypatch)
    screen.printed()
    screen.event("tool", name="run_command", arguments=GIT_SHOW, purpose=WHY)
    assert screen.printed().rstrip() == f"  ⏺ {WHY}  run_command(cd /x && git show --stat)"
    # Without one, the line is the call
    screen.event("tool", name="run_command", arguments=GIT_SHOW)
    assert screen.printed().rstrip() == "  ⏺ run_command(cd /x && git show --stat)"
    # Waiting for a background helper: a tool and a summary
    screen.event("tool", tool="delegate", summary="waiting for helper h1")
    assert screen.printed().rstrip() == "  ⏺ waiting for helper h1  delegate"


def test_a_narrow_screen_keeps_the_purpose_and_the_name_on_one_line(monkeypatch):
    screen = Screen(monkeypatch, width=52)
    screen.printed()
    screen.event("tool", name="run_command", arguments=GIT_SHOW, purpose=WHY)
    assert screen.printed().rstrip() == f"  ⏺ {WHY}  run_command"


@pytest.mark.parametrize("depth", [0, 1, 3])
def test_a_long_purpose_is_cut_to_one_line_at_every_depth(monkeypatch, depth):
    names = ["run_command", "server_" + "t" * 57]
    purposes = ["Check that the merge " * 5 + "holds together", "マージの結果を確認" * 13]
    for width, why, name in product([20, 40, 80], purposes, names):
        screen = Screen(monkeypatch, width=width)
        screen.event("step", step="nested", agent="helper", depth=depth)
        screen.printed()
        for arguments in (GIT_SHOW, '{"task": "' + "確認" * 40 + '", "n": 1}'):
            screen.event("tool", step="nested", name=name, arguments=arguments, purpose=why)
            shown = screen.printed()
            [line] = shown.splitlines()
            line = line.rstrip()
            indent, case = " " * ((depth + 1) * 2), (width, name, shown)
            assert cell_len(line) <= width and line.startswith(f"{indent}⏺ {why[:2]}") and "…" in line, case
            assert f"  {name[:3]}"[:4] in line[len(indent) + 2:], case


@pytest.mark.parametrize("width", [40, 80])
def test_wide_arguments_after_a_purpose_stay_on_its_line(monkeypatch, width):
    screen = Screen(monkeypatch, width=width)
    screen.printed()
    screen.event("tool", name="look", arguments='{"task": "' + "確認" * 40 + '", "n": 1}', purpose="Check it")
    [line] = screen.printed().splitlines()
    assert cell_len(line.rstrip()) <= width and line.startswith("  ⏺ Check it  look(") and line.rstrip().endswith(")")


def test_the_name_after_the_purpose_is_dim(monkeypatch):
    screen = Screen(monkeypatch)
    out = io.StringIO()
    screen.activity.console = Console(file=out, width=100, force_terminal=True, color_system="standard")
    screen.event("tool", name="look", arguments='{"path": "a.py"}', purpose=WHY)
    assert f"{WHY}\x1b[2m  look(a.py)\x1b[0m" in out.getvalue()


def test_the_status_line_times_this_model_call_not_the_request(monkeypatch):
    screen = Screen(monkeypatch)
    screen.event("tool", name="run_command", arguments=GIT_SHOW, purpose=WHY)
    screen.now += 526
    assert screen.status()[0] == f"code · {WHY}  8m 46s"
    screen.event("tool_done", name="run_command", result="ok")
    screen.event("turn", turn=12, max=50)
    screen.now += 14
    doing, totals = screen.status()
    assert doing == f"code · {WHY} · waiting for its model  14s"
    # The request's own time stays, under it
    assert totals.startswith("9m 0s · turn 12/50")
    screen.event("delta", kind="thinking", text="hm")
    screen.now += 3
    assert screen.status()[0] == f"code · {WHY} · thinking  17s"


def test_the_status_line_is_as_before_when_no_purpose_or_step_is_known(monkeypatch):
    screen = Screen(monkeypatch)
    screen.event("turn", turn=1, max=50)
    screen.now += 5
    assert screen.status()[0] == "code is waiting for its model  5s"
    screen.event("tool", name="run_tests", arguments='{"path": "tests"}')
    screen.now += 2
    assert screen.status()[0] == "code is running run_tests tests  2s"


def test_the_step_in_progress_shows_until_the_plan_moves_on(monkeypatch):
    screen = Screen(monkeypatch)
    screen.event("current_step", text="Check the merge result")
    screen.event("tool", name="run_command", arguments=GIT_SHOW, purpose=WHY)
    assert screen.status()[0] == f"code · Check the merge result · {WHY}  0s"
    screen.event("tool", name="run_tests", arguments="{}")
    assert screen.status()[0] == "code · Check the merge result · running run_tests  0s"
    screen.event("tool_done", name="run_tests", result="ok")
    screen.now += 14
    assert screen.status()[0] == "code · Check the merge result · waiting for its model  14s"
    # The flow comes back to the agent: it's still on that step
    screen.event("step_done", next=["check"], elapsed=1)
    screen.event("step", agent="code", round=2)
    assert screen.status()[0].startswith("code · Check the merge result")
    screen.event("current_step", text="")
    assert screen.status()[0] == "code is waiting for its model  0s"


def test_a_request_shows_nothing_of_the_one_before_it():
    import asyncio

    from modulus.core.resources.runtime.terminal.textual_app import ModulusTerminalApp
    from tests.test_session_bus import _wait_for, make_chat
    from tests.tui_helpers import _render_activity_to_text

    chat, shown, doing, published = make_chat(), [], [], []

    def push(node, text, session_id=None, on_event=None, cancel=None):
        where = {"flow": "code", "step": "lead", "depth": 0}
        first = text == "first"
        on_event({"event": "step", "agent": "code", "round": 1, **where})
        on_event({"event": "turn", "turn": 1, "max": 9, **where})
        if first:
            on_event({"event": "current_step", "text": "Fix the parser", **where})
        shown.append(_render_activity_to_text(chat.tasks.current.activity))
        doing.append(chat.tasks.current.doing)
        on_event({"event": "tool", "name": "look", "arguments": "{}", **({"purpose": WHY} if first else {}), **where})
        shown.append(_render_activity_to_text(chat.tasks.current.activity))
        doing.append(chat.tasks.current.doing)
        # It ends in the middle, as a stopped or failed request does: no tool_done, no step_done
        return "ok"
    chat.deployment.push = push
    chat.publish_attach = published.append  # type: ignore[method-assign]

    async def talk():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            for n, text in enumerate(("first", "second"), 1):
                app._dispatch_text(text)
                assert await _wait_for(lambda n=n: len(shown) == 2 * n and chat.tasks.current.activity is None)
    asyncio.run(talk())
    assert "code · Fix the parser" in shown[0] and WHY in shown[1]
    for text in shown[2:]:
        assert "Fix the parser" not in text and WHY not in text
    assert "code is waiting for its model" in shown[2] and "code is running look" in shown[3]
    assert doing == ["thinking", WHY, "thinking", "running look"]
    # What `modulus attach` and `modulus events` get: the purpose as a field of its own, when there is one
    calls = [m["event"] for m in published if m.get("type") == "event" and m["event"]["event"] == "tool"]
    assert [(c.get("purpose"), c["arguments"]) for c in calls] == [(WHY, "{}"), (None, "{}")]
    assert "purpose" not in calls[1]


def test_another_helper_of_the_same_tool_starts_without_the_last_ones_step(monkeypatch):
    screen = Screen(monkeypatch)
    for n in range(2):
        screen.event("step", step="delegate", agent="code_worker", depth=1, round=1)
        shown = screen.activity._doing(screen.activity.running[-1]).plain
        assert shown == "code_worker is waiting for its model  0s", n
        screen.event("current_step", step="delegate", text="Rename it")
        screen.event("step_done", step="delegate", depth=1, elapsed=1)


@pytest.mark.parametrize("width", [30, 40, 60, 80])
def test_long_agent_and_tool_names_leave_room_for_the_time(monkeypatch, width):
    screen = Screen(monkeypatch, width=width)
    screen.event("step", step="other", agent="code_" + "a" * 50)
    screen.event("tool", step="other", name="server_" + "t" * 57, arguments=GIT_SHOW)
    screen.now += 75
    line = screen.status()[0]
    assert line.endswith("  1m 15s") and cell_len(line) <= width - 2


@pytest.mark.parametrize("why", [WHY, "マージの結果が正しいかどうかを確認するため"])
@pytest.mark.parametrize("width", [30, 40, 60, 80])
def test_a_narrow_screen_clips_the_purpose_never_the_time(monkeypatch, width, why):
    screen = Screen(monkeypatch, width=width)
    screen.event("current_step", text="Check that the merge result is what was asked for")
    screen.event("tool", name="run_command", arguments=GIT_SHOW, purpose=why)
    screen.now += 75
    line = screen.status()[0]
    assert line.endswith("  1m 15s") and why[:4] in line and cell_len(line) <= width - 2
    screen.event("tool_done", name="run_command", result="ok")
    screen.event("turn", turn=2, max=50)
    screen.now += 14
    line = screen.status()[0]
    assert line.endswith("waiting for its model  14s" if width >= 60 else "· waiting  14s")
    assert "· Chec" in line and cell_len(line) <= width - 2
    screen.event("tool", name="run_command", arguments=GIT_SHOW)
    line = screen.status()[0]
    assert "running run_com" in line and line.endswith("  0s") and cell_len(line) <= width - 2


def test_the_mode_still_shows_under_the_input_box(monkeypatch):
    screen = Screen(monkeypatch)
    screen.activity.input_box = lambda: ("", [], None, {"mode": "auto mode"})
    screen.event("tool", name="run_command", arguments=GIT_SHOW, purpose=WHY)
    screen.printed()
    screen.console.print(screen.activity)
    shown = screen.printed()
    assert f"code · {WHY}" in shown and "auto mode · enter queues message" in shown


def test_the_terminals_own_status_says_the_purpose(monkeypatch):
    screen = Screen(monkeypatch)
    said = []
    screen.activity.reports = SimpleNamespace(status=lambda state, msg="": said.append(msg))
    screen.event("tool", name="run_command", arguments=GIT_SHOW, purpose=WHY)
    screen.event("tool", name="run_command", arguments=GIT_SHOW)
    assert said == [f"code: {WHY}", "code is calling run_command"]


def test_trace_shows_the_raw_call_with_its_purpose():
    from modulus.core.resources.runtime.terminal import TerminalChat

    chat = TerminalChat(None, "chat", Console(file=io.StringIO()))  # type: ignore[arg-type]
    out = io.StringIO()
    chat._trace_step({"step": "lead", "agent": "code", "elapsed": 1, "tool_calls": [
        {"name": "run_command", "arguments": {"command": "git show"}, "result": "ok", "purpose": WHY},
        {"name": "look", "arguments": {"path": "a.py"}, "result": "ok"}]}, 0,
        console=Console(file=out, width=100, color_system=None))
    lines = [line.strip() for line in out.getvalue().splitlines()]
    assert f"⏺ run_command(git show)  {WHY}" in lines and "⏺ look(a.py)" in lines


def test_a_question_kept_for_the_person_is_about_the_action_not_the_purpose(repo, monkeypatch):
    from modulus.cli.commands.init import HOME_TEMPLATE
    from modulus.core.build import load_function

    monkeypatch.delenv("UNATTENDED_APPROVAL_POLICY", raising=False)
    tools = {name: Function(name, load_function(f"{HOME_TEMPLATE}/functions/code.{name}"))
             for name in ("run_command", "ask_user")}
    command = "touch made.txt"
    llm = ScriptedLLM(tool_call("run_command", command=command, purpose="Mark the build"),
                      tool_call("run_command", command=command, purpose="Try the marker again"),
                      tool_call("ask_user", question="Which one?", purpose="Pick a database"), "waiting",
                      tool_call("run_command", command=command, purpose="Do what was allowed"), "done")
    box = TaskInbox(lambda text: None)
    with with_inbox(box), unattended():
        agent, events = run(llm, tools)
        kept = box.kept_questions()
        assert not (repo / "made.txt").exists()
        assert len(kept) == 2 and command in kept[0].question and kept[1].question == "Which one?"
        assert "Mark the build" not in kept[0].question
        agent.message(box.answer_question(kept[0].id, "yes"))
    assert (repo / "made.txt").exists()
    assert [(e["purpose"], "purpose" in e["arguments"]) for e in tool_events(events)] == [
        ("Mark the build", False), ("Try the marker again", False), ("Pick a database", False),
        ("Do what was allowed", False)]


def test_the_todo_list_tells_the_status_line_its_item_in_progress(repo):
    from modulus.cli.commands.init import HOME_TEMPLATE
    from modulus.core.build import load_function

    todo = Function("todo_write", load_function(f"{HOME_TEMPLATE}/functions/code.todo_write"))
    llm = ScriptedLLM(tool_call("todo_write", items=["[x] Read it", "[>] Add the check"]),
                      tool_call("todo_write", items=["[x] Read it", "[x] Add the check"]), "done")
    _, events = run(llm, {"todo_write": todo})
    assert [e["text"] for e in events if e["event"] == "current_step"] == ["Add the check", ""]
