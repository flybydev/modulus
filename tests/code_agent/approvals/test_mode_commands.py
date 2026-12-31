# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The chat's commands for the approval mode, and the mode a request that runs goes by."""
import threading
from types import SimpleNamespace

import pytest
from code_tools.approvals import permissions

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core import settings
from modulus.core.resources.agent import Agent
from modulus.core.resources.human import asking
from modulus.core.resources.tool import Function
from tests.support.approvals import Person, mode, says
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.tool_parts import shell


@pytest.fixture
def approvals_chat(tmp_path, monkeypatch):
    """The code agent's chat, in a project that sets no mode: say(text) runs a command and returns what it printed."""
    import tomllib

    from tests.support.tui import _chat

    monkeypatch.chdir(tmp_path)
    chat, buf = _chat()
    with open(f"{HOME_TEMPLATE}/flows/code.toml", "rb") as f:
        params = tomllib.load(f)["node"]["chat"]
    params["settings"]["approvals"]["note"] = f"{HOME_TEMPLATE}/{params['settings']['approvals']['note']}"
    chat.deployment.config.nodes = {chat.node: SimpleNamespace(params=params)}

    def say(text):
        buf.truncate(0)
        buf.seek(0)
        chat.handle(text, task=chat.tasks.current)
        return " ".join(buf.getvalue().split())
    return SimpleNamespace(chat=chat, say=say)


@pytest.mark.parametrize("command", ["/permissions mode", "/approvals"])
def test_the_mode_commands_set_the_mode_the_ladder_reads(command, approvals_chat):
    for value in ("ask", "allow", "auto"):
        approvals_chat.say(f"{command} {value}")
        assert settings.var("CODE_APPROVALS") == value and permissions.approval_mode() == value
    approvals_chat.say(f"{command} default")
    assert settings.var("CODE_APPROVALS") is None


def test_a_mode_set_while_a_request_runs_decides_its_next_action(approvals_chat, repo, classifier):

    model, person = classifier(says("allow")), Person("no")
    approvals_chat.say("/permissions mode ask")

    def act(n: int) -> str:
        return shell._approve(f"touch {n}.txt") or "went ahead"    # through permit

    def person_sets(value: str) -> str:
        # From the chat's thread, as typing it there does
        typed = threading.Thread(target=approvals_chat.say, args=(f"/permissions mode {value}",))
        typed.start()
        typed.join(10)
        return "set"
    agent = Agent("a", ScriptedLLM(
        tool_call("act", n=1), tool_call("person_sets", value="allow"), tool_call("act", n=2),
        tool_call("person_sets", value="auto"), tool_call("act", n=3),
        tool_call("person_sets", value="ask"), tool_call("act", n=4), "done"),
        tools={"act": Function("act", act), "person_sets": Function("person_sets", person_sets)}, max_iter=10)
    with asking(person):
        assert agent.message("touch some files") == "done"
    results = [call.result for call in agent.last_tool_calls if call.name == "act"]
    assert ["declined" in r for r in results] == [True, False, False, True]
    # Asked in ask mode only, and the classifier in auto only
    assert ["touch 1.txt" in person.asked[0][0], "touch 4.txt" in person.asked[1][0]] == [True, True]
    assert len(person.asked) == 2 and len(model.asked) == 1


@pytest.mark.parametrize("command", ["/permissions", "/permissions mode", "/approvals"])
def test_a_mode_command_alone_shows_the_mode_and_what_each_does(command, approvals_chat):
    settings.set_var("CODE_APPROVALS", "allow")
    said = approvals_chat.say(command)
    assert "how commands are approved: allow" in said
    assert "ask you're asked about each action" in said and "auto a cheap model" in said
    assert "allow ordinary actions" in said
    assert settings.var("CODE_APPROVALS") == "allow"


def test_an_unknown_mode_or_subcommand_names_the_valid_ones_and_changes_nothing(approvals_chat):
    approvals_chat.say("/permissions mode ask")
    assert "/permissions mode takes ask, auto, allow or default" in approvals_chat.say("/permissions mode yolo")
    assert "/permissions mode ask | auto | allow" in approvals_chat.say("/permissions allow")
    assert settings.all_vars() == {"CODE_APPROVALS": "ask"}


def test_a_mode_set_in_the_chat_wins_over_the_environment(approvals_chat, monkeypatch):
    mode(monkeypatch, "allow")
    approvals_chat.say("/permissions mode ask")
    assert permissions.approval_mode() == "ask"


@pytest.mark.parametrize("where", ["session", "environment", "file"])
@pytest.mark.parametrize("value", ["", "ask", "auto", "allow", "ALLOW", " ask ", "classifier", "alow"])
def test_the_status_line_shows_the_mode_the_ladder_uses(where, value, approvals_chat, tmp_path, monkeypatch):
    from modulus.terminal.commands import settings_commands

    if where == "session":
        settings.set_var("CODE_APPROVALS", value)
    elif where == "environment":
        mode(monkeypatch, value)
    else:
        (tmp_path / "modulus.toml").write_text(f'[vars]\nCODE_APPROVALS = "{value}"\n')
        approvals_chat.chat.deployment.vars = {"CODE_APPROVALS": value}
    assert settings_commands.mode_text(approvals_chat.chat) == f"{permissions.approval_mode()} mode"
