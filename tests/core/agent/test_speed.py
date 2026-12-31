# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Running faster and spending under control: parallel read-only tools, /budget and /cost in the terminal chat."""
import io
import threading
import time

from rich.console import Console

from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.tool import Function, function
from modulus.core.serving.deployment import Deployment
from modulus.terminal import TerminalChat
from tests.core.test_cost import PricedLLM
from tests.support.deployments import parse_deployment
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


def chat(*replies, flow_text='[node.a]\nagent = "a"'):
    agent = Agent("a", PricedLLM(*replies))
    parser = TomlParser()
    flows = {"f": Flow(parser.parse_flow_text("f", flow_text), {"a": agent})}
    config = parse_deployment("d", '[terminal.t]\ninput = "f"\n[flow.f]\ninput = "t"')

    class Source:
        deployment = Deployment(config, flows)

    out = io.StringIO()
    return TerminalChat(Source(), "t", console=Console(file=out, width=100, color_system=None)), out


def test_budget_replaces_the_flows_limit_and_the_session_cap_stops_new_requests():
    # Each reply costs $1.55; the flow allows $1 a run
    c, out = chat("one", "two", "three", flow_text='[flow]\nmax_cost = 1.0\n[node.a]\nagent = "a"')
    c.handle("/budget 10")
    assert c.send("hi").response == "one"
    c.handle("/budget session 3")
    assert c.send("again").response == "two"     # $3.10 spent: the session cap is reached
    event = c.send("more")
    assert event.response is None and "budget of $3.00 is used up" in out.getvalue()
    c.handle("/cost")
    text = out.getvalue()
    assert "This chat: $3.10 over 2 replies" in text and "a" in text
    c.handle("/budget off")
    c.handle("/budget session off")
    assert c.send("ok now").response == "three"


def test_budget_off_lifts_the_flows_limit_and_default_brings_it_back(monkeypatch):
    # Each model call costs $1.55; the flow allows $1 a run, so a second call in one reply is stopped
    from tests.core.test_cost import call

    def two_calls() -> list:
        return [call("noop"), "done"]

    flow_text = '[flow]\nmax_cost = 1.0\n[node.a]\nagent = "a"'
    c, out = chat(*two_calls(), *two_calls(), *two_calls(), flow_text=flow_text)
    c.handle("/budget session 2")
    c.handle("/budget off")
    assert "Each reply may cost any amount" in out.getvalue()
    assert c.session_limit is None
    # Over the flow's $1 and the old $2 chat cap, and the agent kept using tools
    assert c.send("go").response == "done"
    assert "stopped calling tools" not in out.getvalue()
    c.handle("/budget default")
    assert "the flow's own max_cost" in out.getvalue().strip().splitlines()[-1]
    # Past the flow's $1, the person is asked; when they say stop, the agent answers with what it has
    monkeypatch.setattr("sys.stdin", io.StringIO("3\n"))
    c.send("again")
    assert "The budget of the flow f ($1.00) is used up" in out.getvalue()
    assert "stopped calling tools" in out.getvalue()


def test_budget_zero_still_means_off():
    c, out = chat("one")
    c.handle("/budget 0")
    assert "Each reply may cost any amount" in out.getvalue()
