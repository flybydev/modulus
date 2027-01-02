# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Approvals for terminal panes: what is typed into one or closes it, which pane a label names, and a line that connects an MCP
server.
"""
import contextlib
import json
from types import SimpleNamespace

import pytest
from code_tools import state
from code_tools.approvals import permissions, saved_rules
from code_tools.coordination import rex
from code_tools.coordination.sessions import is_own_worker
from code_tools.editing import files

from modulus.core.resources.human import asking, question_summary, unattended
from modulus.core.resources.inbox import TaskInbox, with_inbox
from tests.support.approvals import CONNECT_LINE, Person, mode, says, write_rules
from tests.support.tool_parts import refused, shell


@pytest.mark.parametrize("use", [
    lambda: rex.open_terminal(), lambda: rex.open_terminal("npm run dev"), lambda: rex.read_terminal("block:9"),
    lambda: rex.close_terminal("block:9"), lambda: rex.send_terminal("block:9", text="ls"),
    lambda: rex.send_terminal("block:9", key="enter"),
    lambda: rex.watch_terminal("block:9", until_pattern="block"),
])
def test_every_rex_approval_goes_through_the_ladder(repo, panes, classifier, use):
    model, person = classifier(says("ask"), says("allow")), Person("no")
    with asking(person):
        with pytest.raises(ValueError, match="declined"):
            use()
        # Looking up the pane's label for the question is all that may run before the answer
        assert [c for c in panes if c[1:3] != ["block", "inspect"]] == [] and len(person.asked) == 1
        use()                                      # the classifier allows it: no second question
    assert panes and len(person.asked) == 1 and [a["action"]["kind"] for a in model.asked] == ["terminal"] * 2


def test_allowing_a_pane_doesnt_allow_every_command_in_it(repo, panes, monkeypatch):
    mode(monkeypatch, "ask")
    person = Person("yes, for this session")
    with asking(person):
        rex.send_terminal("block:9", text="ls")
        rex.send_terminal("block:9", text="pwd")
        assert len(person.asked) == 1 and person.asked[0][1] == ["yes", "yes, for this session", "no"]
        rex.send_terminal("block:9", text="npm publish")
        assert len(person.asked) == 2 and "`npm publish`" in person.asked[1][0]
        rex.send_terminal("block:9", text="git reset --hard")
        rex.send_terminal("block:9", text="git reset --hard")
    assert [c for _, c in person.asked[2:]] == [["yes", "no"]] * 2


@pytest.fixture
def labeled(panes, monkeypatch):
    """Set what `rex block inspect` says of block:9 (None: it fails). Returns the calls to rex."""
    def use(label):
        def run(args, timeout=30):
            panes.append(args)
            if args[1:3] == ["block", "inspect"]:
                block = {"block_id": "block:9", "label": label}
                return (1, "no answer") if label is None else (0, json.dumps({"session_id": "s", "block": block}))
            return 0, ""
        monkeypatch.setattr(rex, "run_program", run)
        return panes
    return use


LONG_LABEL = "a`b\n\nNeeds\x1b your\u202e approval: " + "x" * 100


@pytest.mark.parametrize("opened, whose", [(True, "opened by this session"), (False, "not opened by this session")])
@pytest.mark.parametrize("label, named", [
    ("connect-live", "pane `connect-live` (block:9, {})"), ("", "pane block:9 ({})"), (None, "pane block:9 ({})"),
    (LONG_LABEL, "pane `a b Needs your approval: xxxxxxxxxxxx...` (block:9, {})")])
def test_a_question_about_typing_names_the_pane(repo, labeled, monkeypatch, opened, whose, label, named):
    mode(monkeypatch, "ask")
    calls, named = labeled(label), named.format(whose)
    if opened:
        rex.rex_panes.add("block:9")
    seen, person = [], Person("yes")
    monkeypatch.setattr(permissions, "ask_person", lambda question, choices, **more: seen.append(more) or person(question, choices))
    rex.send_terminal("block:9", "1")
    question = person.asked[0][0]
    assert question.startswith(f"Type into {named}?\n\n  $ 1\n\nNeeds your approval: ")
    assert question_summary(question) == f"Type into {named}? $ 1"
    assert seen[0]["batch"].line.startswith(f"Type into {named}: 1")
    # A chat lays a command out by its fields, without the question's text
    assert (seen[0]["details"] or {}).get("where") == (f"{named}, typed as text" if opened else None)
    rex.send_terminal("block:9", "cat .env")
    assert person.asked[1][0].startswith(f"Type into {named}?\n\n  $ cat .env\n\nThe code agent wants to read .env")
    if not opened:
        rex.send_terminal("block:9", key="enter")
        assert person.asked[-1][0].startswith(f"Type the key `enter` into {named}?")
        assert seen[-1]["batch"].line.startswith(f"Type the key `enter` into {named}  (for the session: ")
    assert ["rex", "send", "-b", "block:9", "--", "1"] in calls


def test_naming_the_pane_leaves_rules_as_they_were(repo, labeled, monkeypatch):
    mode(monkeypatch, "ask")
    calls, person = labeled("connect-live"), Person("yes, for this session")
    with asking(person):
        rex.send_terminal("block:9", "npm publish")
        rex.send_terminal("block:9", key="enter")
    assert {"rex:send block:9", "npm publish", "rex:key enter block:9"} <= state.approved_keys
    state.approved_keys.clear()
    calls.clear()
    write_rules('allow = ["npm publish", "rex:send block:9", "rex:key enter block:9"]\n')
    person = Person("no")
    with asking(person):
        rex.send_terminal("block:9", "npm publish")
        rex.send_terminal("block:9", key="enter")
        rex.rex_panes.add("block:9")
        rex.send_terminal("block:9", "npm publish")
    # No question, so the label isn't looked up either
    assert person.asked == [] and [c for c in calls if c[1] == "block"] == []
    named, plain = shell.command_action("npm publish", pane="pane block:9"), shell.command_action("npm publish")
    assert permissions.action_identity(named) == permissions.action_identity(plain)
    assert permissions._choices(named) == permissions._choices(plain) and named.keys == plain.keys


def test_a_yes_for_later_counts_only_for_typing_into_the_pane_it_named(repo, panes, monkeypatch):
    mode(monkeypatch, "ask")
    labels = {"chat": "block:9"}

    def run(args, timeout=30):
        panes.append(args)
        if args[1:3] != ["block", "inspect"]:
            return 0, ""
        return 0, json.dumps({"session_id": "s", "block": {"block_id": labels.get(args[-1], args[-1])}})
    monkeypatch.setattr(rex, "run_program", run)
    rex.rex_panes.update({"block:8", "block:9"})
    rex._rex_labels.add("chat")
    inbox = TaskInbox(lambda text: None)

    def waits(use):
        """Whether it's left for the person, whose question is then taken away again."""
        try:
            refused = use()
        except ValueError as e:
            refused = str(e)
        for kept in inbox.kept_questions():
            inbox.drop_question(kept.key)
        return "not done" in (refused or "")

    def typed_in(pane):
        return lambda: rex.send_terminal(pane, "1") and None

    def yes_to(pane):
        with pytest.raises(ValueError, match="not done"):
            rex.send_terminal(pane, "1")
        [kept] = inbox.kept_questions()
        inbox.answer_question(kept.id, "yes")
    with with_inbox(inbox), unattended():
        yes_to("block:9")
        assert waits(typed_in("block:8")) and waits(lambda: shell._approve("1"))
        assert not waits(typed_in("block:9")) and waits(typed_in("block:9"))      # once
        yes_to("chat")
        assert not waits(typed_in("block:9"))
        yes_to("chat")
        labels["chat"] = "block:8"
        assert waits(typed_in("chat"))                # the label is another pane's now
        assert not waits(typed_in("block:9"))
    assert [c[3] for c in panes if c[1] == "send"] == ["block:9"] * 3
    # A label is looked up once for a call, also when nothing is asked
    panes.clear()
    rex.send_terminal("chat", "ls")
    assert [c[1] for c in panes] == ["block", "capture", "send", "send-key"]


@pytest.mark.parametrize("opened", [True, False], ids=["its own pane", "another pane"])
@pytest.mark.parametrize("call", [{"text": "1"}, {"key": "enter"}])
def test_a_label_that_moves_while_its_question_is_open_doesnt_move_the_text(repo, panes, monkeypatch, opened, call):
    mode(monkeypatch, "ask")
    labels = {"chat": "block:9"}

    def run(args, timeout=30):
        panes.append(args)
        if args[1:3] == ["block", "inspect"]:
            return 0, json.dumps({"session_id": "s", "block": {"block_id": labels[args[-1]], "label": "chat"}})
        # The pane shows a /connect line, so that a key is asked about in its own pane too
        return 0, f"> {CONNECT_LINE}\n" if args[1] == "capture" and "key" in call else ""
    monkeypatch.setattr(rex, "run_program", run)
    if opened:
        rex.rex_panes.add("block:9")
        rex._rex_labels.add("chat")
    asked = []

    def moves(question, choices):
        asked.append(question)
        labels["chat"] = "block:8"
        return "yes"
    with asking(moves):
        assert rex.send_terminal("chat", **call).endswith("to Rex pane chat")
    assert asked and all("(block:9, " in question for question in asked)
    assert [c[1] for c in panes].count("block") == 1
    used = [c for c in panes if c[1] in ("capture", "send", "send-key")]
    assert {c[c.index("-b") + 1] for c in used} == {"block:9"} and {c[1] for c in used} >= {"capture", "send-key"}


@pytest.fixture
def opens(repo, panes, monkeypatch):
    """Open pane block:9 with a label, as the agent does. `labels` is where rex finds each label, `calls` what it was told."""
    mode(monkeypatch, "allow")
    labels = {}

    def run(args, timeout=30):
        panes.append(args)
        if args[1] == "split":
            return 0, '{"block_ids": ["block:9"]}'
        if args[1:3] == ["block", "inspect"]:
            found = labels.get(args[-1])
            block = {"block_id": found, "label": args[-1]}
            return (0, json.dumps({"session_id": "s", "block": block})) if found else (1, "not found")
        return 0, "done\n" if args[1] == "capture" else ""
    monkeypatch.setattr(rex, "run_program", run)

    def use(label):
        state.approved_keys.add("rex:open")
        rex.open_terminal(label=label)
        panes.clear()
        return SimpleNamespace(labels=labels, calls=panes)
    return use


PANE_TOOLS = {
    "send text": lambda pane: rex.send_terminal(pane, "ls"), "send key": lambda pane: rex.send_terminal(pane, key="up"),
    "read": lambda pane: rex.read_terminal(pane),
    "watch": lambda pane: rex.watch_terminal(pane, until_pattern="done"), "close": lambda pane: rex.close_terminal(pane)}


def acted_on(calls):
    """The panes rex was told to do something with, and how many it was asked to look up."""
    looked = [c for c in calls if c[1:3] == ["block", "inspect"]]
    return {c[c.index("-b") + 1] if "-b" in c else c[-1] for c in calls if c not in looked}, len(looked)


@pytest.mark.parametrize("use", PANE_TOOLS.values(), ids=PANE_TOOLS)
def test_a_label_that_moved_to_anothers_pane_isnt_this_sessions(opens, use):
    pane = opens("chat")
    pane.labels["chat"] = "block:8"
    person = Person("no", "yes")
    with asking(person):
        with pytest.raises(ValueError, match="declined"):
            use("chat")
        assert acted_on(pane.calls) == (set(), 1) and len(person.asked) == 1
        assert "block:8, not opened by this session" in person.asked[0][0]
        pane.calls.clear()
        use("chat")
        assert acted_on(pane.calls) == ({"block:8"}, 1) and len(person.asked) == 2
        # A label that leads nowhere isn't known to be its own either
        pane.labels.clear()
        pane.calls.clear()
        person.answers = ["no"]
        with pytest.raises(ValueError, match="declined"):
            use("chat")
    assert acted_on(pane.calls) == (set(), 1) and len(person.asked) == 3


def test_a_label_that_moves_while_closing_is_asked_about_doesnt_move_the_close(opens):
    pane = opens("chat")
    pane.labels["theirs"] = "block:7"
    asked = []

    def moves(question, choices):
        asked.append(question)
        pane.labels["theirs"] = "block:6"
        return "yes"
    with asking(moves):
        rex.close_terminal("theirs")
    assert acted_on(pane.calls) == ({"block:7"}, 1)
    assert asked[0].startswith("Close Rex terminal pane `theirs` (block:7, not opened by this session)?")
    # Nor does a yes to a question that waited: the pane it was about isn't the one the label leads to by then
    pane.calls.clear()
    inbox = TaskInbox(lambda text: None)
    with with_inbox(inbox), unattended():
        for moved_to in ("block:5", "block:5"):
            with pytest.raises(ValueError, match="not done"):
                rex.close_terminal("theirs")
            [kept] = inbox.kept_questions()
            inbox.answer_question(kept.id, "yes")
            pane.labels["theirs"] = moved_to
        rex.close_terminal("theirs")
    assert acted_on(pane.calls)[0] == {"block:5"}


@pytest.mark.parametrize("use", PANE_TOOLS.values(), ids=PANE_TOOLS)
def test_a_pane_this_session_opened_is_used_by_its_label_and_its_id(opens, use):
    pane = opens("chat")
    pane.labels.update({"chat": "block:9", "9": "block:9"})
    person = Person("no")
    with asking(person):
        # Another name for it is asked about, as before
        with pytest.raises(ValueError, match="declined"):
            use("9")
        assert len(person.asked) == 1
        for name, looked_up in (("block:9", 0), ("chat", 1)):
            rex.rex_panes.add("block:9")       # closing it forgets it
            pane.calls.clear()
            use(name)
            assert acted_on(pane.calls) == ({"block:9"}, looked_up), name
    assert len(person.asked) == 1


def test_a_label_that_reads_like_a_panes_id_doesnt_make_that_pane_this_sessions(opens):
    opens("block:8")
    with asking(Person("no")), pytest.raises(ValueError, match="declined"):
        rex.read_terminal("block:8")
    assert not is_own_worker({"rex_block": "block:8"}) and is_own_worker({"rex_block": "block:9"})


@pytest.fixture
def named_panes(repo, panes, monkeypatch):
    """Two panes this session didn't open, `chat` (block:9) and `logs` (block:8), found as rex does: a label in any case."""
    mode(monkeypatch, "ask")
    labels = {"block:9": "chat", "block:8": "logs"}

    def run(args, timeout=30):
        panes.append(args)
        if args[1:3] != ["block", "inspect"]:
            return 0, "done\n" if args[1] == "capture" else ""
        found = [pane for pane, label in labels.items() if args[-1].casefold() in (pane, pane[6:], label.casefold())]
        if len(found) != 1:
            return 3, f'Error: block target "{args[-1]}" {"is ambiguous" if found else "not found"}'
        return 0, json.dumps({"session_id": "s", "block": {"block_id": found[0], "label": labels[found[0]]}})
    monkeypatch.setattr(rex, "run_program", run)
    return labels


def questions_for(use, pane, answer="no"):
    """The questions about using a pane, and whether a rule forbade it."""
    person = Person(answer)
    with asking(person):
        try:
            use(pane)
        except ValueError as e:
            return len(person.asked), "forbids" in str(e)
    return len(person.asked), False


VERBS = {"send text": "send", "send key": "key enter", "read": "read", "watch": "watch", "close": "close"}
USES = {**PANE_TOOLS, "send key": lambda pane: rex.send_terminal(pane, key="enter")}
ASKED, ALLOWED, FORBIDDEN = (1, False), (0, False), (0, True)


@pytest.mark.parametrize("tool", VERBS)
def test_a_yes_for_the_session_stays_with_the_pane_when_its_label_moves(named_panes, tool):
    use = USES[tool]
    assert questions_for(use, "chat", "yes, for this session") == ASKED
    assert state.approved_keys >= {f"rex:{VERBS[tool]} block:9"}
    assert [questions_for(use, pane) for pane in ("chat", "block:9", "logs")] == [ALLOWED, ALLOWED, ASKED]
    named_panes.update({"block:9": "old", "block:8": "chat"})
    assert [questions_for(use, pane) for pane in ("chat", "old", "block:9")] == [ASKED, ALLOWED, ALLOWED]


@pytest.mark.parametrize("tool", VERBS)
def test_a_rule_for_a_pane_counts_by_its_id_and_its_label(named_panes, tool):
    use, verb = USES[tool], VERBS[tool]
    wrong = []
    for rule, by_label, by_id, other in [
            # An allow for a label covers the label only, and one for an ID each name that leads to that pane
            ('allow = ["rex:{} chat"]', ALLOWED, ASKED, ASKED), ('allow = ["rex:{} block:9"]', ALLOWED, ALLOWED, ASKED),
            ('allow = ["rex:{} c*"]', ALLOWED, ASKED, ASKED), ('allow = ["rex:{} b*"]', ASKED, ALLOWED, ASKED),
            ('allow = ["rex:{}"]', ALLOWED, ALLOWED, ALLOWED),
            ('deny = ["rex:{} chat"]', FORBIDDEN, FORBIDDEN, ASKED), ('deny = ["rex:{} block:9"]', FORBIDDEN, FORBIDDEN, ASKED),
            ('deny = ["rex:{} CH*"]', FORBIDDEN, FORBIDDEN, ASKED), ('deny = ["rex:{} 9"]', FORBIDDEN, FORBIDDEN, ASKED),
            ('deny = ["rex:* chat"]', FORBIDDEN, FORBIDDEN, ASKED), ('deny = ["rex:other chat"]', ASKED, ASKED, ASKED)]:
        write_rules(rule.format(verb) + "\n")
        got = [questions_for(use, pane) for pane in ("chat", "block:9", "logs")]
        wrong += [(rule, got)] * (got != [by_label, by_id, other])
    assert wrong == []


@pytest.mark.parametrize("tool", VERBS)
def test_a_deny_rule_for_a_label_wins_over_an_allow_for_the_id(named_panes, tool):
    state.approved_keys.add(f"rex:{VERBS[tool]} block:9")
    write_rules(f'allow = ["rex:*"]\ndeny = ["rex:{VERBS[tool]} chat"]\n')
    assert [questions_for(USES[tool], pane) for pane in ("block:9", "9", "BLOCK:9", "Chat")] == [FORBIDDEN] * 4


@pytest.mark.parametrize("tool", VERBS)
def test_a_pane_that_cant_be_told_is_asked_about_whatever_is_allowed(named_panes, monkeypatch, classifier, tool):
    classifier(says("allow"))
    verb = VERBS[tool]
    state.approved_keys.update({f"rex:{verb} chat", f"rex:{verb} block:9", f"rex:{verb} block:7"})
    write_rules(f'allow = ["rex:*", "rex:{verb} chat"]\n')
    named_panes["block:8"] = "chat"
    person = Person("no")
    for approvals in ("allow", "auto"):
        mode(monkeypatch, approvals)
        for pane in ("chat", "gone"):        # the label of two panes, and of none
            with asking(person), pytest.raises(ValueError, match="declined"):
                USES[tool](pane)
    assert [choices for _, choices in person.asked] == [["yes", "no"]] * 4
    # Nor does an ID count when there's a deny rule for a label, and the pane's label can't be found
    assert questions_for(USES[tool], "block:7") == ALLOWED
    write_rules(f'deny = ["rex:{verb} chat"]\n')
    assert questions_for(USES[tool], "block:7") == ASKED


# A line that connects an MCP server, typed into a pane: only the person decides on it.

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
    monkeypatch.setattr(rex, "run_program", run)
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
        rex.rex_panes.add("block:9")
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
    rex.rex_panes.add("block:9")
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
    rex.rex_panes.add("block:9")
    person = Person("yes")
    with asking(person):
        rex.send_terminal("block:9", "npm publish")
        assert [c for _, c in person.asked] == [["yes", "no"]] and "/connect" in person.asked[0][0]
        # The screen of a pane it didn't open is read only once that pane may be used at all
        rex.rex_panes.clear()
        person.answers, looked = ["no"], []
        run = rex.run_program
        monkeypatch.setattr(rex, "run_program", lambda args, timeout=30: looked.append(" ".join(args[1:3])) or run(args))
        with pytest.raises(ValueError, match="declined"):
            rex.send_terminal("block:9", key="enter")
        assert looked == ["block inspect"] and len(person.asked) == 2 and "/connect" not in person.asked[1][0]
        state.approved_keys.add("rex:key enter block:9")
        with pytest.raises(ValueError, match="declined"):
            rex.send_terminal("block:9", key="enter")
        assert "send-key -b" not in looked and len(person.asked) == 3 and "/connect" in person.asked[2][0]
        # From then on there's one question for each call, also when no answer was for the session
        state.approved_keys.clear()
        with pytest.raises(ValueError, match="declined"):
            rex.send_terminal("block:9", key="enter")
    assert "send-key -b" not in looked and len(person.asked) == 4 and "/connect" in person.asked[3][0]


def test_a_question_that_opens_before_the_text_or_its_enter_is_sent_holds_it_back(repo, panes, monkeypatch):
    open_now, sent = [], []

    def refuse(*_):
        if open_now:
            raise ValueError("a question is open")
    monkeypatch.setattr(rex, "refuse_typing", refuse)
    monkeypatch.setattr(rex, "run_program", lambda args, timeout=30: (
        open_now.append(sent.append(args[1])) if args[1] in ("send", "send-key") else None) or (0, ""))
    with asking(lambda *_: open_now.append(1) or "yes"), refused("a question is open"):
        rex.send_terminal("block:9", "yes")
    assert not sent
    open_now.clear()
    with asking(lambda *_: "yes"), refused("a question is open"):
        rex.send_terminal("block:9", "yes")
    assert sent == ["send"]


@pytest.mark.parametrize("line", [CONNECT_LINE, "/permissions allow 1 always"])
def test_a_question_about_such_a_line_or_the_rules_file_is_marked_as_only_the_persons(repo, chat_pane, monkeypatch, line):
    mode(monkeypatch, "allow")
    rules = saved_rules.user_rules_file()
    write_rules(f'allow = ["*", "rex:*", "read: {rules.parent}", "write: {rules.parent}"]\n')
    files.read_file(str(rules))
    rex.rex_panes.add("block:9")
    inbox = TaskInbox(lambda text: None)
    with with_inbox(inbox), unattended():
        for ask in (lambda: rex.send_terminal("block:9", line), lambda: shell.run_command(f"rex send '{line}'"),
                    lambda: rex.open_terminal(f"modulus -m '{line}'"), lambda: shell.run_command(f"echo > {rules}"),
                    lambda: rex.send_terminal("block:9", f"rm {rules}"), lambda: files.write_file(str(rules), "")):
            with refused("waiting"):
                ask()
    assert [kept.info.get("person_only") for kept in inbox.kept_questions()] == [True] * 6


def test_a_rule_that_denies_a_pane_wins_over_asking_about_a_connect_line(repo, chat_pane):
    write_rules('deny = ["rex:*"]\n')
    person = Person("yes")
    with asking(person), pytest.raises(ValueError, match="forbids"):
        rex.send_terminal("block:9", CONNECT_LINE)
    assert person.asked == [] and chat_pane.typed == []


def test_other_text_in_a_pane_is_no_question_for_the_person(repo, chat_pane, classifier, monkeypatch):
    mode(monkeypatch, "allow")
    model = classifier(says("allow"))
    rex.rex_panes.add("block:9")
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
