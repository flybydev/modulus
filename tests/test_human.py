# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Asking the person running a request a question mid-run (modulus.core.resources.human)."""
import io

import pytest
from rich.console import Console

from modulus.core.models import FlowConfig, StepConfig
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import NoOneToAsk, ask_user, asking, can_ask, pick
from modulus.core.resources.runtime.terminal import TerminalChat
from modulus.core.resources.tool import Function, function

from tests.test_memory import ScriptedLLM, tool_call


def test_answers_are_read_against_the_choices():
    choices = ["yes", "no"]
    assert pick("2", choices) == "no"
    assert pick("Y", choices) == "yes"
    assert pick("no, run the tests first", choices) == "no, run the tests first"
    assert pick("  anything  ", None) == "anything"


def test_without_an_asker_no_one_can_be_asked():
    assert not can_ask()
    with pytest.raises(NoOneToAsk):
        ask_user("Proceed?")
    with asking(lambda question, choices: f"{question} -> {choices[0]}"):
        assert ask_user("Proceed?", ["yes", "no"]) == "Proceed? -> yes"
    assert not can_ask()


@function("Delete everything")
def dangerous() -> str:
    return "deleted" if ask_user("Delete everything?", ["yes", "no"]) == "yes" else "kept it"


class TimedLLM(ScriptedLLM):
    def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
        return super().chat(messages, system, tools, on_delta)


def test_a_tool_inside_a_step_with_a_timeout_can_still_ask():
    agent = Agent("a", TimedLLM(tool_call("dangerous"), "done"), tools={"dangerous": Function("dangerous", dangerous)})
    config = FlowConfig("f", steps={"a": StepConfig("a", agent="a", timeout=30)})
    with asking(lambda question, choices: "no"):
        Flow(config, {"a": agent}).run("go")
    assert agent.last_tool_calls[0].result == "kept it"


def test_the_terminal_chat_asks_and_passes_the_answer_back(monkeypatch):
    agent = Agent("a", ScriptedLLM(tool_call("dangerous"), "All gone"), tools={"dangerous": Function("dangerous", dangerous)})
    parser = TomlParser()
    flows = {"f": Flow(parser.parse_flow_text("f", '[step.a]\nagent = "a"'), {"a": agent})}
    config = parser.parse_deployment_text("d", '[terminal.t]\ninput = "f"\n[flow.f]\ninput = "t"')

    class Source:
        deployment = Deployment(config, flows)

    out = io.StringIO()
    chat = TerminalChat(Source(), "t", console=Console(file=out, width=100, color_system=None))
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    event = chat.send("clean up")
    assert event.response == "All gone"
    assert agent.last_tool_calls[0].result == "deleted"
    text = out.getvalue()
    assert "Question" in text and "Delete everything?" in text and "1. yes  2. no" in text and "⎿  yes" in text
