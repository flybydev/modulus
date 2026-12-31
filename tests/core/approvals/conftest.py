# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Fixtures of the tests of approvals."""
from types import SimpleNamespace

import pytest
from code_tools import session_tools
from code_tools.approvals import rule_commands
from code_tools.editing import files

from modulus.core.resources.agent import Agent
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.resources.tool import Function
from modulus.terminal.screen import bottom_dock
from tests.support.fakes import ScriptedLLM
from tests.support.sessions import make_chat
from tests.support.tool_parts import shell


@pytest.fixture
def ask_mode(monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    monkeypatch.setattr(rule_commands, "_listed", {})


@pytest.fixture
def inbox(repo, monkeypatch):
    """An automatic turn's inbox, with what's delivered to the task in `got`."""
    monkeypatch.delenv("UNATTENDED_APPROVAL_POLICY", raising=False)
    got: list[str] = []
    box = TaskInbox(got.append)
    with with_inbox(box):
        yield SimpleNamespace(box=box, got=got, repo=repo)


@pytest.fixture
def code_chat(repo, monkeypatch):
    """A chat whose requests run an agent with the code agent's tools and a scripted model."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    monkeypatch.delenv("UNATTENDED_APPROVAL_POLICY", raising=False)
    monkeypatch.setattr(bottom_dock, "KEPT_QUESTION_PAUSE", 0.0)

    def make(*replies):
        llm = ScriptedLLM(*replies)
        tools = {name: Function(name, tool) for name, tool in {
            "run_command": shell.run_command, "read_file": files.read_file,
            "edit_file": files.edit_file, "ask_user": session_tools.ask_user}.items()}
        agent = Agent("code", llm, "p", tools=tools)
        answers: list[str] = []
        requests: list[str] = []

        def reply(text):
            requests.append(text)
            answers.append(agent.message(text))
            return answers[-1]
        return SimpleNamespace(chat=make_chat(reply), llm=llm, answers=answers, requests=requests)
    return make
