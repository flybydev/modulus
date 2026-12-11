# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Checkpoints inside a step: a crashed agent request resumes at the round it reached, without paying twice."""
import json

import pytest

from modulus.core.resources.agent import Agent
from modulus.core.resources.llm.messages import (
    Image,
    Message,
    ToolCall,
    ToolResult,
    message_from_dict,
    message_to_dict,
)
from modulus.core.resources.tool import Function
from modulus.core.runs import Checkpoint
from tests.test_cost import PricedLLM, call


class Record:
    def __init__(self):
        self.data = {}

    def save(self):
        pass


class Crash(Exception):
    pass


class CrashingLLM(PricedLLM):
    """Raises on the call after `crash_after` successful ones."""

    def __init__(self, *responses, crash_after):
        super().__init__(*responses)
        self.crash_after = crash_after
        self.calls = 0

    def chat(self, *args, **kwargs):
        if self.calls == self.crash_after:
            raise Crash("boom")
        self.calls += 1
        return super().chat(*args, **kwargs)


def make(llm, ran):
    def look():
        ran.append(1)
        return "seen"
    return Agent("a", llm, tools={"look": Function("look", look)}, max_iter=10)


def test_a_crashed_request_resumes_at_its_turn_and_is_not_charged_twice():
    checkpoint = Checkpoint(Record(), "flow/a")
    ran = []
    first = make(CrashingLLM(call(), call(), "never", crash_after=2), ran)
    with pytest.raises(Crash):
        first.message("go", checkpoint=checkpoint)
    assert len(ran) == 2
    saved = checkpoint.load()
    assert saved["spent"] == pytest.approx(1.55 * 2) and not saved["done"]

    second_llm = PricedLLM("finished")
    second = make(second_llm, ran)
    assert second.message("go", checkpoint=checkpoint) == "finished"
    # No tool ran again, the model was called once, and the two earlier calls are counted once
    assert len(ran) == 2
    assert len(second_llm.messages) == 1 and len(second_llm.messages[0]) == 5
    assert second.last_cost == pytest.approx(1.55 * 3)
    assert len(second.last_tool_calls) == 2
    assert checkpoint.load() == {"done": True}


def test_a_finished_request_runs_again_from_scratch():
    checkpoint = Checkpoint(Record(), "flow/a")
    make(PricedLLM(call(), "one"), []).message("go", checkpoint=checkpoint)
    again = PricedLLM("two")
    agent = make(again, [])
    assert agent.message("go", checkpoint=checkpoint) == "two"
    assert agent.last_cost == pytest.approx(1.55)


def test_messages_round_trip_through_json_with_bytes():
    message = Message(role="user", content="x", tool_calls=[ToolCall("1", "t", {"a": 1}, None, b"\x00\xff")],
                      tool_results=[ToolResult("1", "t", "ok", False, [Image("image/png", b"\x89PNG")], None)],
                      raw={"k": [1]})
    back = message_from_dict(json.loads(json.dumps(message_to_dict(message))))
    assert back == message
