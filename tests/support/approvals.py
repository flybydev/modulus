# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The code agent's approvals: a scripted classifier, the person who answers, saved rules and the decision log."""
import asyncio
import io
import json
import time
import tomllib
from types import SimpleNamespace

import pytest
from code_tools.approvals import classifier, decision_log, saved_rules

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.insights import decision_logs, load_decisions
from modulus.core.project import home
from modulus.core.resources.agent import Agent
from modulus.core.resources.human import PERSON, Answer, question_info
from modulus.core.resources.llm.messages import LLMResponse
from modulus.core.resources.tool import Function
from tests.support.fakes import ScriptedLLM
from tests.support.tool_parts import code

# A command no rule covers and nothing forbids: who decides on it depends on the approval mode
ORDINARY = "touch made.txt"
# The answers an action can get
SHORT_CHOICES = ["yes", "yes, for this session", "yes, always in this workspace", "no", "yes, always in every project"]
# What a person types to connect an MCP server
CONNECT_LINE = "/connect add desk npx server"


class Person:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []
        self.only_theirs = []    # whether each question was marked as only the person's

    def __call__(self, question, choices):
        self.asked.append((question, choices))
        self.only_theirs.append(question_info().get("person_only", False))
        return Answer(self.answers.pop(0) if len(self.answers) > 1 else self.answers[0], PERSON)


class Classifier:
    """Answers each action with the next scripted reply (the last one again after that); an exception is raised."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.asked = []
        self.price = None

    def get_model(self):
        return "classifier"

    def chat(self, messages, system=None, tools=None, timeout=None):
        self.asked.append(json.loads(messages[0].content))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return LLMResponse(text=reply)


def mode(monkeypatch, value):
    monkeypatch.setenv("CODE_APPROVALS", value)


def says(decision, reason="because"):
    return json.dumps({"decision": decision, "reason": reason})


def write_rules(text):
    file = saved_rules.user_rules_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)


def agent_with_shell(*replies, name="lead", **more):
    return Agent(name, ScriptedLLM(*replies), "p", tools=more.pop("tools", {"run_command": Function(
        "run_command", code("run_command"))}), **more)


def decisions():
    file = decision_log.decisions_file()
    return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []


def all_decisions():
    """The decisions, and what a rule or the mode let through, in the order they were logged."""
    return sorted((line for file in decision_logs(home()) for line in load_decisions(file)), key=lambda line: line["at"])


async def until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.02)


SESSION = "yes, for this session"


def answers(answer):
    """Who answers every question with `answer`, and the questions they got."""
    asked = []

    def person(question, choices):
        asked.append((question, choices))
        return Answer(answer, PERSON)
    return person, asked


def never_asked(question, choices=None):
    """The person, in a test where no question should reach them."""
    pytest.fail(f"asked: {question}")


@pytest.fixture
def approvals_chat(tmp_path, monkeypatch):
    """The code agent's chat commands, with no mode set: say(text) returns what it printed. say.chat is the chat."""
    from tests.support.tui import _chat
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MODULUS_HOME", str(home))
    monkeypatch.chdir(home)
    made, buf = _chat()
    params = tomllib.loads((HOME_TEMPLATE / "flows/code.toml").read_text())["node"]["chat"]
    for extra in params["settings"]["approvals"]["subcommands"].values():
        extra["function"] = f"{HOME_TEMPLATE}/{extra['function']}"
    params["settings"]["approvals"]["note"] = f"{HOME_TEMPLATE}/{params['settings']['approvals']['note']}"
    made.deployment.config.nodes = {made.node: SimpleNamespace(params=params)}

    def say(text):
        assert isinstance(buf, io.StringIO)
        buf.truncate(0)
        buf.seek(0)
        made.handle(text, task=made.tasks.current)
        return " ".join(buf.getvalue().split())
    say.chat = made
    return say


def decision(key="make x", session="s1", person="yes", **more):
    return {"at": time.time(), "session": session, "workspace": "/srv/project", "kind": "command", "action": key,
            "keys": [key], "hard_limit": False, "destructive": False, "lasting": True, "person": person,
            "answered_by": PERSON, "outcome": "allowed" if person.startswith("yes") else "declined", **more}


def write_log(lines):
    file = decision_log.decisions_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("".join(json.dumps(line) + "\n" for line in lines))


def scripted_classifier(monkeypatch, decision, reason="because"):
    """Make the classifier answer `decision` to everything. Returned: the list of what it's asked."""
    asked: list[str] = []

    class Fake:
        def chat(self, messages, system=None, tools=None, timeout=None):
            asked.append(messages[-1].content)
            return LLMResponse(text=json.dumps({"decision": decision, "reason": reason}))
    monkeypatch.setattr(classifier, "get_classifier_llm", lambda: Fake())
    return asked


def tool_results(llm) -> list[str]:
    return [r.content for m in llm.messages[-1] for r in (m.tool_results or [])]
