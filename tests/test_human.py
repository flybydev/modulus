# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Asking the person running a request a question mid-run (modulus.core.resources.human)."""
import io

import pytest
from rich.console import Console

from modulus.core.models import FlowConfig, StepConfig
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent, Stopped
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import NoOneToAsk, ask_user, asking, can_ask, pick
from modulus.core.resources.runtime.terminal import TerminalChat
from modulus.core.resources.tool import Function, function
from tests.fakes import ScriptedLLM, tool_call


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
    flows = {"f": Flow(parser.parse_flow_text("f", '[node.a]\nagent = "a"'), {"a": agent})}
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


def _run_choose(keys, choices):
    parser = TomlParser()
    config = parser.parse_deployment_text("d", '[terminal.t]\ninput = "f"\n[flow.f]\ninput = "t"')

    class Source:
        deployment = Deployment(config, {})

    chat = TerminalChat(Source(), "t", console=Console(file=io.StringIO(), width=100, color_system=None))
    it = iter(keys)
    return chat._choose(choices, read_key=lambda: next(it))


def test_choose_arrow_keys_and_ignores_random_text():
    choices = ["yes", "no"]
    # Random keys are ignored; Down moves to "no", Enter confirms it
    assert _run_choose(["x", "y", "z", "down", "enter"], choices) == "no"
    # Quick-pick by number (including N+1 for Other)
    assert _run_choose(["2"], choices) == "no"
    assert _run_choose(["1"], choices) == "yes"
    assert _run_choose(["3"], choices) is None
    # Navigating to the "Other" option returns None so the caller prompts for free text
    assert _run_choose(["down", "down", "enter"], choices) is None
    # Ctrl+C and Esc cancel
    with pytest.raises(KeyboardInterrupt):
        _run_choose(["c-c"], choices)
    with pytest.raises(KeyboardInterrupt):
        _run_choose(["escape"], choices)


def test_other_choice_does_not_prefix_match_yes(monkeypatch):
    import threading

    from modulus.core.resources.runtime.terminal import Activity

    parser = TomlParser()
    config = parser.parse_deployment_text("d", '[terminal.t]\ninput = "f"\n[flow.f]\ninput = "t"')

    class Source:
        deployment = Deployment(config, {})

    out = io.StringIO()
    console = Console(file=out, width=100, color_system=None, force_terminal=True)
    chat = TerminalChat(Source(), "t", console=console)
    chat.interactive = True
    monkeypatch.setattr(chat, "_choose", lambda choices: None)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "yes, after running pytest")

    class FakeEvent:
        cancel = threading.Event()

    asked = {"question": "Run it?", "choices": ["yes", "no"], "answer": None, "done": threading.Event()}
    chat._answer(asked, None, Activity(console, False, chat.reports), FakeEvent())
    assert asked["answer"] == "yes, after running pytest"


def test_tool_value_error_omits_exception_type():
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.llm.messages import ToolCall

    class _FailTool:
        def call(self, _args):
            raise ValueError("the person declined to run this command")

    agent = Agent("a", llm=None, tools={"run_command": _FailTool()})
    res = agent._run_tool(ToolCall("1", "run_command", {}))
    assert res.is_error is True
    assert res.content == "Error: the person declined to run this command"
    assert "ValueError" not in res.content


class _FailingLLM(ScriptedLLM):
    def __init__(self, fail_count: int, *responses):
        super().__init__(*responses)
        self.fail_count = fail_count
        self.attempts = 0

    def get_model(self):
        return "test-model"

    def chat(self, messages, system=None, tools=None, on_delta=None):
        self.attempts += 1
        if self.attempts <= self.fail_count:
            raise ConnectionError("connection reset by peer")
        return super().chat(messages, system, tools, on_delta)


def test_model_call_failure_retry_succeeds_when_asking():
    llm = _FailingLLM(1, "recovered")
    agent = Agent("a", llm)
    asked = []

    def asker(question, choices):
        asked.append((question, choices))
        return "Retry"

    with asking(asker):
        result = agent.message("hello")

    assert result == "recovered"
    assert llm.attempts == 2
    assert len(asked) == 1
    question, choices = asked[0]
    assert "test-model" in question
    assert "ConnectionError" in question
    assert "connection reset by peer" in question
    assert choices == ["Retry", "Stop"]


def test_model_call_failure_stop_raises_stopped_when_asking():
    llm = _FailingLLM(1, "recovered")
    agent = Agent("a", llm)

    with asking(lambda question, choices: "Stop"):
        with pytest.raises(Stopped):
            agent.message("hello")

    assert llm.attempts == 1


def test_model_call_failure_propagates_without_asking():
    llm = _FailingLLM(1, "recovered")
    agent = Agent("a", llm)

    with pytest.raises(ConnectionError, match="connection reset by peer"):
        agent.message("hello")

    assert llm.attempts == 1


def test_a_question_carries_structured_details_for_the_asker():
    from modulus.core.resources.human import ask_user, asking, question_info

    seen = []

    def asker(question, choices):
        seen.append(question_info())
        return "yes"
    with asking(asker):
        ask_user("Run this?", ["yes", "no"], details={"command": "make build", "where": "repo"})
        ask_user("Plain?", ["yes", "no"])
    assert seen[0]["approval"] == {"command": "make build", "where": "repo"}
    assert "approval" not in seen[1]


def test_a_request_is_saved_with_its_task_before_the_chat_ends(tmp_path, monkeypatch):
    from modulus.core.sessions import list_sessions

    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    agent = Agent("a", ScriptedLLM("done"))
    parser = TomlParser()
    flows = {"f": Flow(parser.parse_flow_text("f", '[node.a]\nagent = "a"'), {"a": agent})}
    config = parser.parse_deployment_text("d", '[terminal.t]\ninput = "f"\n[flow.f]\ninput = "t"')

    class Source:
        deployment = Deployment(config, flows)

    chat = TerminalChat(Source(), "t", console=Console(file=io.StringIO(), width=100, color_system=None))
    chat.send("fix the flaky test")
    # The terminal may close without a clean exit: --continue still needs this request
    [entry] = [e for e in list_sessions("d", str(tmp_path)) if e.get("id") == chat.session_id]
    requests = entry["tasks"][0].get("requests") or []
    assert [r["text"] for r in requests] == ["fix the flaky test"]
