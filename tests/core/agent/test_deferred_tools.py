# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tools on demand (`deferred_tools`): left out of model calls until the agent loads them with `load_tools`."""
from modulus.core.resources.agent import Agent
from modulus.core.resources.agent.deferred import unwrapped
from modulus.core.resources.agent.loop import answer
from modulus.core.resources.llm.messages import ToolCall
from modulus.core.resources.tool import Tool, ToolSpec
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.projects import AGENT, project_problems


class Echo(Tool):
    def __init__(self, name):
        super().__init__(name)

    def spec(self):
        return ToolSpec(self.name, f"Says {self.name}.\nSecond line that must not be listed.")

    def run(self, arguments):
        return f"{self.name} ran"


class Recording(ScriptedLLM):
    def __init__(self, *responses):
        super().__init__(*responses)
        self.tool_names = []

    def chat(self, messages, system=None, tools=None, on_delta=None):
        self.tool_names.append([t.name for t in tools or []])
        return super().chat(messages, system, tools, on_delta)


def agent(*replies):
    llm = Recording(*replies)
    tools = {"now": Echo("now"), "later": Echo("later"), "other": Echo("other")}
    return Agent("a", llm, tools=tools, deferred_tools=["later", "other"]), llm


def test_deferred_tools_are_not_sent_and_load_tools_lists_them():
    a, llm = agent("hi")
    a.message("go", session_id="s")
    assert llm.tool_names[0] == ["now", "load_tools"]
    description = a.tools["load_tools"].spec().description
    assert "- later: Says later." in description and "- other: Says other." in description
    assert "Second line" not in description


def test_load_tools_adds_them_after_the_always_sent_ones_and_they_stay():
    a, llm = agent(tool_call("load_tools", names=["later"]), tool_call("later"), "done")
    a.message("go", session_id="s")
    assert llm.tool_names[0] == ["now", "load_tools"]
    assert llm.tool_names[1] == ["now", "load_tools", "later"]
    assert llm.tool_names[2] == ["now", "load_tools", "later"]
    assert a.last_tool_calls[1].result == "later ran"
    a.message("again", session_id="s")
    assert llm.tool_names[-1] == ["now", "load_tools"]


def test_using_a_deferred_tool_without_loading_it_names_load_tools():
    a, _ = agent(tool_call("later"), "ok")
    a.message("go", session_id="s")
    result = a.last_tool_calls[0].result
    assert "load_tools" in result and "later" in result and "ran" not in result


def test_loading_an_unknown_name_is_an_error_that_lists_the_choices():
    a, _ = agent(tool_call("load_tools", names=["nope"]), "ok")
    a.message("go", session_id="s")
    result = a.last_tool_calls[0].result
    assert "nope" in result and "later" in result


def test_verify_catches_unknown_deferred_names(tmp_path):
    tool = '\n[tool.t]\ntype = "function"\nfunction = "@builtin:x.y"\n'
    bad = AGENT.replace('llm = "m"', 'llm = "m"\ntools = ["t"]\ndeferred_tools = ["ghost"]') + tool
    problems = project_problems(tmp_path / "bad", {"agents/a.toml": bad})
    assert any("deferred_tools" in p and "ghost" in p for p in problems)


def test_a_kept_conversation_keeps_the_tools_it_loaded():
    from modulus.core.resources.llm.messages import Message
    a, llm = agent("done")
    earlier = Message(role="assistant", content="", tool_calls=[ToolCall(id="1", name="load_tools", arguments={"names": ["later"]})])
    from modulus.core.resources.llm.messages import ToolResult
    result = Message(role="tool", tool_results=[ToolResult("1", "load_tools", "Loaded: later")])
    answer(a, [Message(role="user", content="first"), earlier, result, Message(role="user", content="more")], None, 3)
    assert llm.tool_names[0] == ["now", "load_tools", "later"]


def test_load_tools_without_a_running_agent_is_an_error():
    import pytest

    from modulus.core.resources.agent.deferred import LoadTools
    with pytest.raises(RuntimeError):
        LoadTools({"later": Echo("later")}).run({"names": ["later"]})


def through_call_tool(**arguments):
    reply = tool_call("call_tool")
    reply.tool_calls[0].arguments = arguments       # `name` is taken in tool_call
    return reply


def fixed(*replies):
    """An agent on a model that takes no new tools during a request, like claude_code."""
    a, llm = agent(*replies)
    llm.tools_fixed_per_request = True
    return a, llm


def test_a_model_whose_tools_are_fixed_loads_a_definition_and_calls_the_tool_through_call_tool():
    a, llm = fixed(tool_call("load_tools", names=["later"]),
                   through_call_tool(name="later", arguments={}, purpose="Say it"), "done")
    events = []
    a.on_event = events.append
    a.message("go", session_id="s")
    # Its list never changes, so the provider's cache of it holds, and what isn't loaded isn't paid for
    assert llm.tool_names == [["now", "load_tools", "call_tool"]] * 3
    loaded, called = a.last_tool_calls
    assert '"name": "later"' in loaded.result and "Second line" in loaded.result and "other" not in loaded.result
    # Everything after the model sees the tool itself: approvals, hooks and a flow's conditions go by its name
    assert (called.name, called.result, called.purpose) == ("later", "later ran", "Say it")
    assert not [e for e in events if e.get("name") == "call_tool"]


def test_call_tool_takes_what_models_send_and_doesnt_get_around_loading():
    a, _ = fixed(through_call_tool(name="later", arguments={}), "ok")
    a.message("go", session_id="s")
    assert a.last_tool_calls[0].is_error and "load_tools" in a.last_tool_calls[0].result
    cases = {"a string of JSON": ('{"x": 1}', {"x": 1}), "nothing": (None, {}), "not JSON": ("{x", None)}
    wrong = {name: got for name, (sent, wanted) in cases.items()
             if (got := unwrapped(ToolCall("1", "call_tool", {"name": "later", "arguments": sent})).arguments) != wanted}
    assert not wrong


def test_an_agent_without_deferred_tools_gets_no_call_tool():
    llm = Recording("hi")
    llm.tools_fixed_per_request = True
    Agent("a", llm, tools={"now": Echo("now")}).message("go", session_id="s")
    assert llm.tool_names == [["now"]]


def test_a_kept_conversation_with_an_unparsable_load_tools_call_still_runs():
    from modulus.core.resources.llm.messages import Message, ToolResult
    from modulus.core.resources.tool import Function

    agent = Agent("a", ScriptedLLM("ok"), tools={"hi": Function("hi", lambda: "hi")}, deferred_tools=["hi"])
    messages = [Message(role="user", content="earlier"),
                Message(role="assistant", content="", tool_calls=[ToolCall(id="1", name="load_tools", arguments=None)]),
                Message(role="tool", tool_results=[ToolResult("1", "load_tools", "Error: invalid JSON", is_error=True)]),
                Message(role="user", content="now")]
    assert answer(agent, messages, None, 3)[0] == "ok"
