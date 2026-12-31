# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A line that connects an MCP server, typed into a pane: only the person decides on it."""
import contextlib
from types import SimpleNamespace

import pytest
from code_tools import state
from code_tools.approvals import permissions
from code_tools.coordination import rex

from modulus.core.resources.human import asking, unattended
from modulus.core.resources.inbox import TaskInbox, with_inbox
from tests.support.approvals import CONNECT_LINE, Person, mode, says, write_rules
from tests.support.tool_parts import shell


@pytest.fixture
def chat_pane(panes, monkeypatch):
    """A pane with a chat in it: `typed` is what reached it, `screen` what it shows. Its label is `chat`."""
    pane = SimpleNamespace(typed=[], screen="> ")

    def run(args, timeout=30):
        if args[1] in ("send", "send-key"):
            pane.typed.append(args[-1])
        if args[1:3] == ["block", "inspect"]:
            return 0, '{"session_id": "s", "block": {"block_id": "block:9"}}'
        return 0, pane.screen if args[1] == "capture" else ""
    monkeypatch.setattr(rex, "_run", run)
    return pane


# Each way to type the line: what goes before it, and the call that has to be asked about
CONNECT_LINES = {
    "whole": ([], {"text": CONNECT_LINE}),
    "without Enter": ([], {"text": CONNECT_LINE, "enter": False}),
    "other letters": ([], {"text": "  /CONNECT add desk npx server"}),
    "in pieces": ([{"text": "/conn", "enter": False}], {"text": "ect add desk npx server"}),
    "a piece by the pane's label": ([{"text": "/conn", "enter": False, "block": "chat"}], {"text": "ect add desk x"}),
    "in keys": ([{"key": key} for key in "/connec"], {"key": "t"}),
    "completed with Tab": ([{"text": "/con", "enter": False}, {"key": "tab"}], {"text": "add desk npx server"}),
    "with a letter taken back": ([{"text": "/conx", "enter": False}, {"key": "backspace"}], {"text": "nect add desk x"}),
    "the slash last": ([{"text": "connect add desk x", "enter": False}, {"key": "home"}, {"key": "/"}], {"key": "enter"}),
    "with codes in it": ([], {"text": "/conx\x7fnect add desk npx server"}),
}


@pytest.mark.parametrize("opened", [True, False], ids=["its own pane", "another pane"])
@pytest.mark.parametrize("value", ["allow", "auto", "ask"])
def test_a_connect_line_typed_into_a_pane_is_the_persons_to_decide(repo, chat_pane, monkeypatch, classifier, value, opened):
    mode(monkeypatch, value)
    classifier(says("allow"))
    write_rules('allow = ["*", "/connect *", "rex:*"]\n')
    if opened:
        state._rex_panes.add("block:9")
        rex._rex_labels.add("chat")

    def goes_in(last):
        sent = len(chat_pane.typed)
        with contextlib.suppress(ValueError):
            rex.send_terminal("block:9", **last)
        return len(chat_pane.typed) > sent
    wrong = []
    for line, (before, last) in CONNECT_LINES.items():
        rex._typed.clear()
        with asking(Person("yes")):
            for call in before:
                rex.send_terminal(**{"block": "block:9", **call})
        person = Person("no")
        with asking(person):
            wrong += [f"{line}: typed after a no"] * goes_in(last)
        wrong += [f"{line}: {len(person.asked)} questions"] * ([c for _, c in person.asked] != [["yes", "no"]])
        with unattended():
            wrong += [f"{line}: typed in an automatic turn"] * goes_in(last)
    assert wrong == []


SHOWS_CONNECT = f"  /help for commands\n> {CONNECT_LINE}\n"


@pytest.mark.parametrize("call", [{"key": "enter"}, {"text": "add desk npx server"}, {"text": "1", "enter": False}])
def test_a_connect_line_that_the_pane_already_shows_is_the_persons_too(repo, chat_pane, monkeypatch, call):
    # Brought back with Up, completed in the chat, or the question about it: the tool typed none of it
    mode(monkeypatch, "allow")
    write_rules('allow = ["*", "rex:*"]\n')
    state._rex_panes.add("block:9")
    chat_pane.screen = SHOWS_CONNECT
    person = Person("no", "yes")
    with asking(person):
        with pytest.raises(ValueError, match="declined"):
            rex.send_terminal("block:9", **call)
        assert chat_pane.typed == []
        rex.send_terminal("block:9", **call)
        rex.send_terminal("block:9", key="ctrl+c")      # stopping something is never held up
    assert len(person.asked) == 2 and chat_pane.typed[-1] == "ctrl+c"


def test_a_connect_line_on_the_screen_is_asked_about_once_for_each_call(repo, chat_pane, monkeypatch):
    mode(monkeypatch, "ask")
    chat_pane.screen = SHOWS_CONNECT
    state._rex_panes.add("block:9")
    person = Person("yes")
    with asking(person):
        rex.send_terminal("block:9", "npm publish")
        assert [c for _, c in person.asked] == [["yes", "no"]] and "/connect" in person.asked[0][0]
        # The screen of a pane it didn't open is read only once that pane may be used at all
        state._rex_panes.clear()
        person.answers, looked = ["no"], []
        run = rex._run
        monkeypatch.setattr(rex, "_run", lambda args, timeout=30: looked.append(" ".join(args[1:3])) or run(args))
        with pytest.raises(ValueError, match="declined"):
            rex.send_terminal("block:9", key="enter")
        assert looked == ["block inspect"] and len(person.asked) == 2 and "/connect" not in person.asked[1][0]
        state._approved.add("rex:key enter block:9")
        with pytest.raises(ValueError, match="declined"):
            rex.send_terminal("block:9", key="enter")
        assert "send-key -b" not in looked and len(person.asked) == 3 and "/connect" in person.asked[2][0]
        # From then on there's one question for each call, also when no answer was for the session
        state._approved.clear()
        with pytest.raises(ValueError, match="declined"):
            rex.send_terminal("block:9", key="enter")
    assert "send-key -b" not in looked and len(person.asked) == 4 and "/connect" in person.asked[3][0]


def test_a_connect_question_that_waits_is_marked_as_only_the_persons(repo, chat_pane, monkeypatch):
    mode(monkeypatch, "allow")
    state._rex_panes.add("block:9")
    inbox = TaskInbox(lambda text: None)
    with with_inbox(inbox), unattended():
        for ask in (lambda: rex.send_terminal("block:9", CONNECT_LINE), lambda: shell.run_command(f"rex send '{CONNECT_LINE}'"),
                    lambda: rex.open_terminal(f"modulus -m '{CONNECT_LINE}'")):
            with pytest.raises(ValueError, match="waiting"):
                ask()
    assert [kept.info.get("person_only") for kept in inbox.kept_questions()] == [True] * 3


def test_a_rule_that_denies_a_pane_wins_over_asking_about_a_connect_line(repo, chat_pane):
    write_rules('deny = ["rex:*"]\n')
    person = Person("yes")
    with asking(person), pytest.raises(ValueError, match="forbids"):
        rex.send_terminal("block:9", CONNECT_LINE)
    assert person.asked == [] and chat_pane.typed == []


def test_other_text_in_a_pane_is_no_question_for_the_person(repo, chat_pane, classifier, monkeypatch):
    mode(monkeypatch, "allow")
    model = classifier(says("allow"))
    state._rex_panes.add("block:9")
    chat_pane.screen = "$ cat docs/connect.md\nhttps://example.com/connect\n"
    person = Person("no")
    with asking(person):
        for text in ("/cost", "cat docs/connect.md", "dev\nls", "/conn", "ect add"):
            rex.send_terminal("block:9", text)
        for key in ("up", "enter", "ctrl-c"):
            rex.send_terminal("block:9", key=key)
        rex.send_terminal("block:9", "python -m pytest tests/test_x.py")      # after the ctrl-c, with nothing typed
    assert person.asked == []
    # What may write in a folder that isn't known is the model's to allow
    assert [sent["action"]["command"] for sent in model.asked] == ["/cost", "dev\nls", "/conn", "ect add"]


@pytest.mark.parametrize("command, asked", [
    (f"rex send -b block:9 '{CONNECT_LINE}'", True), (f"printf '{CONNECT_LINE}' | rex send && rex send-key enter", True),
    (f"bash -c \"tmux send-keys -t 1 '{CONNECT_LINE}' Enter\"", True), (f"modulus run code -m '{CONNECT_LINE}'", True),
    (f"python3 -c \"import os; os.system('rex send {CONNECT_LINE}')\"", True),
    ("grep -rn /connect docs modulus", False), ("git commit -m 'Ask before rex types /connect'", False),
    ("rex send -b block:9 'make test'", False)])
def test_a_command_that_types_a_connect_line_is_asked_about(repo, monkeypatch, command, asked):
    mode(monkeypatch, "allow")
    write_rules('allow = ["*"]\n')
    action = shell.command_action(command)
    person = Person("no")
    with asking(person):
        assert (permissions.permit(action) is not None) == asked
    assert [choices for _, choices in person.asked] == [["yes", "no"]] * asked
