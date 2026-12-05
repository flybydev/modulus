# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Keeping long requests and conversations within bounds: compact_at, context functions and tool_result_chars."""
from modulus.core.resources.agent import CLEARED, Agent
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.memory import LocalConversationMemory
from modulus.core.resources.tool import Function

from tests.test_memory import ScriptedLLM


class Growing(ScriptedLLM):
    """Each call's prompt is 1000 tokens per message in it, so the request grows as tools run."""

    def chat(self, messages, system=None, tools=None, on_delta=None):
        response = super().chat(messages, system, tools, on_delta)
        response.input_tokens = 1000 * len(messages)
        return response


def look(n):
    return LLMResponse(text="", tool_calls=[ToolCall(id=f"c{n}", name="look", arguments={"n": n})])


def agent(*replies, compact_at=8000):
    return Agent("a", Growing(*replies), tools={"look": Function("look", lambda n: f"result {n} " + "x" * 500)},
                 max_iter=20, compact_at=compact_at)


def test_old_tool_results_are_cleared_first_then_the_work_is_summarized():
    a = agent(*[look(n) for n in range(8)], "Summary: looked at 0 to 5", look(8), "done")
    assert a.message("investigate") == "done"
    warnings = " ".join(a.last_warnings)
    assert "cleared" in warnings and "summarized the work so far" in warnings
    # The summary was asked for with the work so far, and replaced it in the request
    summary_call = next(m for m in a.llm.messages if "will be shortened" in m[-1].content)
    assert any(CLEARED in r.content for m in summary_call for r in m.tool_results)
    last = a.llm.messages[-1]
    assert last[0].content.startswith("investigate") and "Summary: looked at 0 to 5" in last[0].content
    # What's left starts with a model turn whose tool calls still have their results
    assert last[1].role == "assistant" and last[1].tool_calls and last[2].role == "tool"
    assert len(last) < 10


def test_without_compact_at_nothing_is_shortened():
    a = agent(*[look(n) for n in range(8)], "done", compact_at=None)
    assert a.message("investigate") == "done"
    assert not a.last_warnings
    assert not any(CLEARED in r.content for m in a.llm.messages[-1] for r in m.tool_results)


def test_a_context_function_joins_the_prompt_and_a_failing_one_only_warns():
    a = Agent("a", ScriptedLLM("ok", "ok"), context=lambda: "Workspace: /repo, branch main")
    a.message("hi")
    assert "Workspace: /repo, branch main" in a.llm.systems[0]

    def broken():
        raise OSError("git isn't installed")
    a.context = broken
    assert a.message("hi") == "ok"
    assert any("git isn't installed" in w for w in a.last_warnings)


def test_conversation_memory_keeps_as_much_of_tool_results_as_it_is_told():
    memory = LocalConversationMemory("s", tool_result_chars=2000)
    tool = Function("look", lambda n: "y" * 1500)
    a = Agent("a", ScriptedLLM(look(1), "first", "second"), tools={"look": tool}, memories=[memory])
    a.message("one", session_id="s")
    assert len(memory.history("s", "a")[0].tools[0]["result"]) == 1500


def test_a_shared_conversation_is_one_history_for_every_agent():
    memory = LocalConversationMemory("s", shared=True)
    first = Agent("quick", ScriptedLLM("did the quick fix"), memories=[memory])
    second = Agent("lead", ScriptedLLM("carried on"), memories=[memory])
    first.message("fix the typo", session_id="s")
    second.message("now add a test", session_id="s")
    contents = [m.content for m in second.llm.messages[0]]
    assert contents[:2] == ["fix the typo", "did the quick fix"]
