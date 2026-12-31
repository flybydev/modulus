# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Read-only tools called in one turn run at the same time; those that change things run in order."""
import threading
import time

from modulus.core.resources.agent import Agent
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.tool import Function, function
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
