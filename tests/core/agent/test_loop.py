# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The agent's loop: tools called in one turn, the wait before a model call is tried again, and what the person says while it
works.
"""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from modulus.core.resources.agent import Agent, Request, answering, current_request
from modulus.core.resources.human import Waiting, steering
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.tool import Function, Tool, function
from tests.support.fakes import ScriptedLLM


@function("Read slowly", read_only=True)
def slow_read(path: str) -> str:
    time.sleep(0.3)
    return f"read {path} on {threading.current_thread().name}"


@function("Write slowly")
def slow_write(path: str) -> str:
    time.sleep(0.1)
    return f"wrote {path}"


def calls(name, *paths):
    return LLMResponse(text="", tool_calls=[ToolCall(f"c{i}", name, {"path": p}) for i, p in enumerate(paths)])


def test_read_only_calls_in_one_turn_run_at_the_same_time_and_keep_their_order():
    agent = Agent("a", ScriptedLLM(calls("slow_read", "a.py", "b.py", "c.py"), "done"),
                  tools={"slow_read": Function("slow_read", slow_read)})
    started = time.monotonic()
    agent.message("go")
    assert time.monotonic() - started < 0.8          # not 0.9s one after another
    assert [r.result.split(" on ")[0] for r in agent.last_tool_calls] == ["read a.py", "read b.py", "read c.py"]


def test_calls_that_change_things_run_in_order():
    agent = Agent("a", ScriptedLLM(LLMResponse(text="", tool_calls=[ToolCall("1", "slow_read", {"path": "a"}),
                                                                    ToolCall("2", "slow_write", {"path": "a"})]), "done"),
                  tools={"slow_read": Function("slow_read", slow_read), "slow_write": Function("slow_write", slow_write)})
    agent.message("go")
    assert all("MainThread" in r.result for r in agent.last_tool_calls if r.name == "slow_read")


def test_a_call_that_takes_too_long_doesnt_hold_back_the_others_of_its_turn():
    release = threading.Event()

    @function("Read", read_only=True)
    def read(path: str) -> str:
        if path == "stuck":
            release.wait(10)
        return f"read {path}"
    agent = Agent("a", ScriptedLLM(calls("read", "a", "stuck", "b"), "done"), tool_timeout=0.2,
                  tools={"read": Function("read", read)})
    try:
        assert agent.message("go") == "done"
    finally:
        release.set()
    assert [(r.result, r.is_error) for r in agent.last_tool_calls] == [
        ("read a", False), ("Error: tool 'read' timed out after 0.2s", True), ("read b", False)]


@pytest.mark.parametrize("together", [False, True])
def test_a_turn_whose_calls_wait_for_answers_goes_on_with_the_results_it_had(together):
    """Two of its calls wait, one after the other: what ran before each is kept, and only what came after it runs."""
    ran, saved, answers = [], {}, {}
    checkpoint = SimpleNamespace(load=lambda: json.loads(json.dumps(saved)) if saved else None,
                                 save=lambda state: (saved.clear(), saved.update(state)),
                                 record=SimpleNamespace(data={"wait_answers": answers}))

    @function("Read", read_only=together)
    def read(path: str) -> str:
        if path.startswith("ask"):
            raise Waiting(path, "May I?")
        ran.append(path)
        if path == "b":
            raise ValueError("no b")
        return f"read {path}"
    tools = {"read": Function("read", read)}
    llm = ScriptedLLM(calls("read", "a", "b", "ask 1", "c", "ask 2", "d"))
    for key in ("ask 1", "ask 2"):
        with pytest.raises(Waiting):
            Agent("a", llm, tools=tools).message("go", checkpoint=checkpoint)
        assert saved["pending_wait"]["wait_key"] == key
        answers[key] = f"answer to {key}"
    agent = Agent("a", ScriptedLLM("done"), tools=tools)
    assert agent.message("go", checkpoint=checkpoint) == "done"
    assert ran.count("a") == ran.count("b") == 1
    results = [("a", "read a", False), ("b", "Error: no b", True), ("ask 1", "answer to ask 1", False), ("c", "read c", False),
               ("ask 2", "answer to ask 2", False), ("d", "read d", False)]
    assert [(r.arguments["path"], r.result, r.is_error) for r in agent.last_tool_calls] == results
    assert [(r.content, r.is_error) for r in agent.llm.messages[0][-1].tool_results] == [r[1:] for r in results]


def test_a_retry_inside_a_helper_waits_on_its_combined_stop_signal():
    """A helper's stop signal joins its own and its caller's: a model retry's pause has to be able to wait on it."""
    from modulus.core.resources.agent.model_errors import _wait_to_retry
    from modulus.core.resources.agent.stopping import _CombinedEvent

    own, caller = threading.Event(), threading.Event()
    combined = _CombinedEvent(own, caller)
    started = time.monotonic()
    assert _wait_to_retry(0.1, combined) is False                    # nobody stopped it: it waited, then retries
    assert time.monotonic() - started >= 0.09
    threading.Timer(0.05, caller.set).start()
    assert _wait_to_retry(5, combined) is True                        # the caller stopped: it ends early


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


@pytest.mark.parametrize("depth, latest", [(0, "and the docs"), (1, "fix it")], ids=["the person's agent", "a helper"])
def test_only_what_the_person_adds_counts_as_their_latest_message(depth, latest):
    """A helper's come from the agent that called it: it can't grant itself permission that way."""
    queued, seen = ["and the docs"], []

    def look() -> str:
        seen.append(current_request().text)
        return "page"
    once = LLMResponse(text="", tool_calls=[ToolCall("1", "look", {})])
    agent = Agent("a", ScriptedLLM(once, once, "done"), tools={"look": Function("look", look)})
    agent.depth = depth
    with answering(Request("fix it"), agent), steering(lambda: [queued.pop()] if seen and queued else [], threading.Event()):
        agent.message("fix it")
    assert seen == ["fix it", latest]


def test_the_request_given_again_moves_to_the_words_that_interrupt_the_reply_to_it():
    """A provider that starts over gets long tool results cut, so the request can't stay with those."""
    queued, steer = [], threading.Event()

    class Shortened(ScriptedLLM):
        def chat(self, messages, system=None, tools=None, on_delta=None):
            if len(self.messages) == 1:
                queued.append("faster")
                steer.set()
            reply = super().chat(messages)
            on_delta("text", "part")
            return reply

    def drain():
        steer.clear()
        return [queued.pop()] if queued else []
    first = calls("slow_write", "a")
    first.compacted = 1000
    agent = Agent("a", Shortened(first, "cut off", "done"), tools={"slow_write": Function("slow_write", slow_write)})
    agent.on_event = lambda event: None
    with steering(drain, steer):
        assert agent.message("code word heron") == "done"
    result, said = agent.llm.messages[-1][-2:]
    assert result.tool_results[0].content == "wrote a"
    assert said.content.count("code word heron") == 1 and said.content.endswith("faster")


def test_a_request_to_interrupt_that_stays_without_words_cuts_off_only_one_reply():
    steer = threading.Event()
    steer.set()

    class Streaming(ScriptedLLM):
        def chat(self, messages, system=None, tools=None, on_delta=None):
            reply = super().chat(messages)
            on_delta("text", reply.text)
            return reply
    agent = Agent("a", Streaming("cut off", "whole", "too many"))
    agent.on_event = lambda event: None
    with steering(lambda: [], steer):
        assert agent.message("go") == "whole"


def test_a_message_that_comes_before_the_first_tool_call_skips_it():
    queued, steer = [], threading.Event()

    class Interrupted(ScriptedLLM):
        def chat(self, messages, system=None, tools=None):
            reply = super().chat(messages)
            if len(self.messages) == 1:
                queued.append("leave it")
                steer.set()
            return reply

    def drain():
        steer.clear()
        return [queued.pop()] if queued else []
    agent = Agent("a", Interrupted(calls("slow_write", "a"), "done"), tools={"slow_write": Function("slow_write", slow_write)})
    with steering(drain, steer):
        assert agent.message("go") == "done"
    assert "interjected" in agent.last_tool_calls[0].result
    assert agent.llm.messages[-1][-1].content == "leave it"


@pytest.mark.parametrize("said", [["stop, do something else"], []])     # nothing when the queued message is being edited
def test_interjecting_while_tools_run_one_at_a_time_skips_the_rest(said):
    """The skipped calls' results used to leave out the tool's name, which raised TypeError."""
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
