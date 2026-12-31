# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the person says while an agent works: it reaches the agent in the middle of its turn."""
import threading

import pytest

from modulus.core.resources.agent import Agent
from modulus.core.resources.human import steering
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.tool import Tool
from tests.support.fakes import ScriptedLLM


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
