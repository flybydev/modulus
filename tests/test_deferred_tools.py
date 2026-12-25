# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tools on demand (`deferred_tools`): left out of model calls until the agent loads them with `load_tools`."""
from modulus.core.resources.agent import Agent
from modulus.core.resources.tool import Tool, ToolSpec
from tests.fakes import ScriptedLLM, tool_call
from tests.test_flow import AGENT, project_problems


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
    from modulus.core.resources.llm.messages import Message, ToolCall
    a, llm = agent("done")
    earlier = Message(role="assistant", content="", tool_calls=[ToolCall(id="1", name="load_tools", arguments={"names": ["later"]})])
    from modulus.core.resources.llm.messages import ToolResult
    result = Message(role="tool", tool_results=[ToolResult("1", "load_tools", "Loaded: later")])
    a._loop([Message(role="user", content="first"), earlier, result, Message(role="user", content="more")], None, 3)
    assert llm.tool_names[0] == ["now", "load_tools", "later"]


def test_load_tools_without_a_running_agent_is_an_error():
    import pytest

    from modulus.core.resources.agent.deferred import LoadTools
    with pytest.raises(RuntimeError):
        LoadTools({"later": Echo("later")}).run({"names": ["later"]})


def test_a_model_whose_tools_are_fixed_per_request_gets_every_tool_from_the_start():
    # claude_code starts Claude Code with its tool list: a tool loaded mid-request would be named but not callable
    a, llm = agent(tool_call("later"), "done")
    llm.tools_fixed_per_request = True
    a.message("go", session_id="s")
    assert llm.tool_names[0] == ["now", "load_tools", "later", "other"]
    assert a.last_tool_calls[0].result == "later ran"
