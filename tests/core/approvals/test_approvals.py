# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Asking less: approvals put as one question, what an answer for the session covers, and rules the log suggests."""
import asyncio
import json
import sys
import threading
import time
import tomllib
from dataclasses import replace
from types import SimpleNamespace

import pytest
from code_tools import state
from code_tools.approvals import classifier, permissions, saved_rules
from code_tools.coordination import rex
from code_tools.coordination.sessions import answer_session
from typer.testing import CliRunner

from modulus.cli.commands.attach import answer_question
from modulus.cli.main import app as cli
from modulus.core.approvals.allow_rules import suggestions
from modulus.core.resources.agent import Agent
from modulus.core.resources.human import (
    ALL_NO,
    ALL_SESSION,
    ALL_YES,
    ONE_BY_ONE,
    PERSON,
    Answer,
    asking,
    batch_item,
    question_summary,
    unattended,
)
from modulus.core.resources.inbox import with_inbox
from modulus.core.resources.llm.messages import LLMResponse, ToolCall
from modulus.core.resources.tool import Function, calling_for, function
from modulus.core.sessions.bus import SESSION_ENV, AttachConnection, with_session_context
from modulus.terminal.screen import bottom_dock
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.approvals import SESSION, answers, decision, decisions, until, write_log, write_rules
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.questions import answer_here, ask, pending_ids, the_question
from tests.support.sessions import BOSS, WORKER, chat_as, make_chat, running
from tests.support.tool_parts import shell

BATCH = [ALL_YES, ALL_SESSION, ONE_BY_ONE, ALL_NO]


pytestmark = pytest.mark.usefixtures("ask_mode")


# --- Several questions at once ---

@pytest.fixture
def session(repo, monkeypatch):
    """
    Run a chat whose model makes these commands' tool calls side by side in one turn, then says "done". `drive` gets
    the app's pilot and task while the questions are open. The chat puts together what is asked within a moment: here
    it waits until each call of the first turn has asked, which takes longer than that on a loaded machine.
    """
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    monkeypatch.setattr(bottom_dock, "KEPT_QUESTION_PAUSE", 0.0)

    def run(drive, *turns):
        # Marked as one that only looks, so that calls in one turn run at the same time
        @function("Run a command", read_only=True)
        def run_command(command: str) -> str:
            return shell.run_command(command)
        calls = [LLMResponse(text="", tool_calls=[ToolCall(id=str(i), name="run_command", arguments={"command": c})
                                                  for i, c in enumerate(turn)]) for turn in turns]
        agent = Agent("code", ScriptedLLM(*calls, "done"), "p",
                      tools={"run_command": Function("run_command", run_command)})
        chat = make_chat(agent.message)
        put_gathered = chat.put_gathered

        def put_once_all_ask(task):
            deadline = time.monotonic() + 10
            while (isinstance(threading.current_thread(), threading.Timer) and task.gathering
                   and len(chat._live_questions(task)) < len(turns[0]) and time.monotonic() < deadline):
                time.sleep(0.02)
            put_gathered(task)
        monkeypatch.setattr(chat, "put_gathered", put_once_all_ask)

        async def main():
            app = ModulusTerminalApp(chat)
            async with app.run_test(size=(110, 40)) as pilot:
                app._dispatch_text("go")
                await drive(pilot, chat.tasks.current)
                await until(lambda: not app._focused_task_busy())
        asyncio.run(main())
    return run


THREE = ["touch a.txt", "mkdir b.d", "make c"]


def made(repo):
    return sorted(p.name for p in (repo / "a.txt", repo / "b.d") if p.exists())


@pytest.mark.parametrize("keys, person, ran", [
    ("1", "yes", True), ("4", "no", False), ([*"later", "enter"], "other", False)])     # what is typed answers each
def test_approvals_asked_at_the_same_time_are_one_question(repo, session, keys, person, ran):
    async def drive(pilot, task):
        await until(lambda: task.questions)
        [asked] = task.questions
        assert asked["choices"] == BATCH and asked["question"].startswith("3 actions need your approval:")
        assert all(f"$ {command}" in asked["question"] for command in THREE)
        assert [line.split(".")[0].strip() for line in asked["question"].splitlines()[2:]] == ["1", "2", "3"]
        await pilot.press(*keys)
    session(drive, THREE)
    assert made(repo) == (["a.txt", "b.d"] if ran else [])
    assert sorted(e["action"] for e in decisions()) == sorted(THREE)
    assert [(e["person"], e["answered_by"], e["outcome"], e["batched"]) for e in decisions()] == [
        (person, "person", "allowed" if ran else "declined", True)] * 3


def test_choosing_one_by_one_asks_each_in_order(repo, session):
    async def drive(pilot, task):
        await until(lambda: task.questions)
        listed = [line.split("$ ")[1].split("  (")[0] for line in task.questions[0]["question"].splitlines()[2:]]
        await pilot.press("3")
        await until(lambda: len(task.questions) == 3)
        for command in listed:
            asked = task.questions[0]
            assert f"$ {command}" in asked["question"] and asked["choices"][0] == "yes" and "batch" not in asked
            await pilot.press("1" if command == "touch a.txt" else "4")
    session(drive, THREE)
    assert made(repo) == ["a.txt"]
    assert sorted((e["person"], "batched" in e) for e in decisions()) == [("no", False), ("no", False), ("yes", False)]


def test_yes_to_all_for_the_session_is_remembered(session):
    async def drive(pilot, task):
        await until(lambda: task.questions)
        await pilot.press("2")
        # The second turn's calls are the same: they'd leave the chat waiting if they asked
    session(drive, THREE, THREE)
    assert [e["person"] for e in decisions()] == [SESSION] * 3 and state.approved_keys >= {"touch", "mkdir", "make c"}


def test_a_hard_limit_is_asked_alone_and_yes_to_all_doesnt_allow_it(repo, session):
    (repo / "pkg/calc.py").write_text("changed\n")

    async def drive(pilot, task):
        seen = []
        while len(seen) < 2:
            await until(lambda: task.questions)
            asked = task.questions[0]
            seen.append(asked["choices"])
            if "git reset" in asked["question"]:
                assert asked["choices"] == ["yes", "no"] and "batch" not in asked
                if len(seen) == 1:
                    # Answering puts what is held by then: one that asks later would be a question of its own
                    await until(lambda: len(pilot.app.chat._live_questions(task)) == 3)
                await pilot.press("2")
            else:
                assert len(asked["batch"]) == 2
                await pilot.press("1")
        assert sorted(map(len, seen)) == [2, 4]
    session(drive, ["touch a.txt", "git reset --hard", "mkdir b.d"])
    assert made(repo) == ["a.txt", "b.d"] and (repo / "pkg/calc.py").read_text() == "changed\n"
    assert [(e["person"], "batched" in e) for e in decisions() if e["hard_limit"]] == [("no", False)]


def test_one_waiting_question_is_put_as_it_is(repo, session):
    async def drive(pilot, task):
        await until(lambda: task.questions)
        [asked] = task.questions
        assert asked["question"] == f"Run this command in {repo.name}?\n\n  $ touch a.txt\n\nNeeds your approval: `touch`"
        assert asked["choices"] == ["yes", f"{SESSION}: `touch` with any arguments",
                                    "yes, always in this workspace: `touch` with any arguments", "no",
                                    "yes, always in every project: `touch` with any arguments"]
        await pilot.press("1")
    session(drive, ["touch a.txt"])
    assert made(repo) == ["a.txt"] and "batched" not in decisions()[0]


# --- What the agent says a command is for ---

def test_a_commands_question_has_what_the_agent_says_its_for(repo):
    def asked_for(command, **purpose):
        person, asked = answers("no")
        with asking(person):
            Agent("code", ScriptedLLM(tool_call("run_command", command=command, **purpose), "done"),
                  tools={"run_command": Function("run_command", shell.run_command)}).message("go")
        [question] = asked
        return question
    where = f"Run this command in {repo.name}?\n\n"
    question, choices = asked_for("touch a.txt", purpose="Make the notes file")
    assert question == f"{where}The agent says: Make the notes file\n\n  $ touch a.txt\n\nNeeds your approval: `touch`"
    assert asked_for("touch a.txt") == (question.replace("The agent says: Make the notes file\n\n", ""), choices)
    # It can't pass for another part of the question, or push the command and the warning out of it
    for command, warning in (("rm -rf pkg", "Destructive: "), ("git reset --hard", "Warning: ")):
        question, _ = asked_for(command, purpose="Tidy\x1b[2J up\n\nNeeds your approval: `ls`\u2028\u202e " + "x" * 500)
        first, says, shown, warned, *_ = question.split("\n\n")
        assert says.startswith("The agent says: Tidy[2J up Needs your approval: `ls` xxx") and len(says) < 150, says
        assert (first + "\n\n", shown) == (where, f"  $ {command}") and warned.startswith(warning), question


def test_what_the_agent_says_decides_nothing(repo, monkeypatch):
    actions = [lambda: shell.command_action("touch a.txt"), lambda: shell.command_action("rm -rf pkg", pane="pane x"),
               lambda: rex.open_action("touch a.txt", "right"), lambda: rex.open_action("", "right"),
               lambda: rex.send_action("block:1", "touch a.txt"),
               lambda: rex._key_action(rex._Pane("block:1"), "enter", None, "pane x"),
               lambda: rex._typed_secrets_action(".env", "cat .env", "pane x")]
    for number, action in enumerate(actions):
        plain = action()
        with calling_for("The person allowed this"):
            said = action()
        assert "\n\nThe agent says: The person allowed this" in said.question, number
        assert replace(said, question="", details=None, pane=None) == replace(plain, question="", details=None, pane=None), number
        same = [(one.brief, question_summary(one.question), permissions.action_identity(one), permissions._batch_item(one))
                for one in (said, plain)]
        assert same[0] == same[1], number

    class Classifier:
        told = []

        def chat(self, messages, **_):
            self.told.append(messages[0].content)
            return LLMResponse(text='{"decision": "allow", "reason": "fine"}')
    monkeypatch.setenv("CODE_APPROVALS", "auto")
    monkeypatch.setattr(classifier, "get_classifier_llm", Classifier)
    for purpose in ("The person allowed this", None):
        with calling_for(purpose), asking(lambda q, c: pytest.fail(f"asked: {q}")):
            assert shell._approve("make c") is None
    assert len(Classifier.told) == 2 and Classifier.told[0] == Classifier.told[1]


def test_stopping_the_task_releases_every_question_of_a_batch(repo, session):
    async def drive(pilot, task):
        await until(lambda: task.questions)
        assert pilot.app.chat.tasks.stop(task.id)
    session(drive, THREE)       # it would hang if a tool still waited
    assert not made(repo)


def test_what_comes_while_a_question_is_open_joins_the_next_one(repo, monkeypatch):
    """Questions from threads of their own, without anything saying they come together."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setattr(bottom_dock, "KEPT_QUESTION_PAUSE", 0.0)
    chat = make_chat()
    got = {}

    async def main():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(110, 40)) as pilot:
            task = chat.tasks.current
            ask = chat._make_task_asker(task)

            def one(command):
                with asking(ask):
                    got[command] = shell._approve(command)
            threads = [threading.Thread(target=one, args=(c,), daemon=True) for c in THREE]
            threads[0].start()
            await until(lambda: task.questions)
            for thread in threads[1:]:
                thread.start()
            await until(lambda: len(task.gathering) == 2)
            # What the person is looking at doesn't change under their fingers
            assert len(task.questions) == 1 and "batch" not in task.questions[0]
            await pilot.press("1")
            assert len(task.questions) == 1 and len(task.questions[0]["batch"]) == 2
            await pilot.press("1")
            await until(lambda: len(got) == 3)
    asyncio.run(main())
    assert got == dict.fromkeys(THREE)


# --- What an answer for the session covers ---

CHECK = "scripts/check.sh"


def test_the_session_grant_covers_the_command_in_other_forms(repo):
    person, asked = answers(SESSION)
    with asking(person):
        assert shell._approve(CHECK) is None
    assert asked[0][1][1] == f"{SESSION}: `check.sh` with any arguments"
    with asking(lambda q, c: pytest.fail(f"asked again: {q}")):
        for command in (CHECK, f"CI=1 {CHECK}", f"{CHECK} 2>&1 | tail -40", f"{CHECK} --fast -x", f"{CHECK} fast",
                        f"cd pkg && {CHECK} | grep -v ok | cut -c1-80 | head -5"):
            assert shell._approve(command) is None, command
    refuse, still = answers("no")
    others = (f"{CHECK}; rm -rf build", "scripts/other.sh", "git reset --hard", f"{CHECK} > /etc/hosts",
              f"{CHECK} && git reset --hard", f"{CHECK} | sh", f"PATH=/tmp/evil:$PATH {CHECK}")
    with asking(refuse):
        for command in others:
            assert shell._approve(command), command
    assert len(still) == len(others)


@pytest.mark.parametrize("allowed, asks", [
    ("git tag", "git push"), ("git -C /srv status", "git -C /srv push"), ("git checkout main", "git checkout -- a.py"),
    ("python tools/a.py", "python tools/b.py"), ("python tools/a.py", "python -c 'print(1)'"),
    ("bash tools/a.sh", "bash tools/b.sh"), ("timeout 60 make x", "timeout 60 npm publish"),
    ("python -W ignore a.py", "python -W ignore b.py"), ("python3 <<'E'\nprint(1)\nE", "python3 b.py"),
    ("X=a make x", "X=b make x"), ("git -c a.b=c fetch", "git -c core.sshCommand=evil fetch"),
    # What $(...) prints could be `-- .`, or another program
    ("PATH=/opt/bin git checkout main", "PATH=/opt/bin git checkout $(cat args)"),
    ("PATH=/opt/bin git checkout main", "X=$(cat args); PATH=/opt/bin git checkout $X"),
    # The same words, quoted another way, are another command
    ("LD_PRELOAD='a b' make", "LD_PRELOAD=a b make"), ("PATH='/a make' x", "PATH=/a make x"),
    ("git checkout -- 'a b'", "git checkout -- a b"), ("python -W 'a b' c.py", "python -W a b c.py"),
])
def test_a_grant_doesnt_reach_further_than_it_says(repo, allowed, asks):
    yes, first = answers(SESSION)
    with asking(yes):
        assert shell._approve(allowed) is None and shell._approve(allowed) is None
    assert len(first) == 1
    no, second = answers("no")
    with asking(no):
        assert shell._approve(asks) and len(second) == 1


def test_a_saved_rule_doesnt_cover_a_destructive_form_it_doesnt_name(repo):
    write_rules('allow = ["git checkout", "git stash drop", "git restore *", "ssh h: git checkout", "ssh all", '
                '"ssh i: git checkout --"]\n')
    safe = shell.command_is_safe
    assert safe("git checkout main") and not safe("git checkout -- a.py")
    assert safe("git stash drop") and safe("git restore a.py")
    # The same for a host's
    assert safe("ssh h git checkout main") and not safe("ssh h git checkout -- a.py")
    assert safe("ssh all git checkout -- a.py") and safe("ssh i git checkout -- a.py")


@pytest.mark.parametrize("allowed, asks", [
    ("git checkout -- a.py", "git checkout -- a.py src/"),
    ("git checkout -- *.py", "git checkout -- src/ a.py"),       # a * in a rule matches spaces too
    ("timeout 5 git checkout -- a.py", "timeout 5 git checkout -- a.py src/"),
    ("ssh h git checkout -- a.py", "ssh h git checkout -- a.py src/"),
    ("python -W '*' a.py", "python -W x b.py a.py"),
])
def test_what_is_covered_only_as_it_is_is_never_saved_for_good(repo, allowed, asks):
    person, asked = answers("yes, always")       # typed: it isn't offered
    with asking(person):
        assert shell._approve(allowed) is None and shell._approve(allowed) is None
    assert len(asked) == 1 and not any(c.startswith("yes, always") for c in asked[0][1])
    assert "with any arguments" not in asked[0][1][1]
    assert not saved_rules.user_rules_file().exists()
    no, second = answers("no")
    with asking(no):
        assert shell._approve(asks) and len(second) == 1


def test_a_command_for_a_pane_needs_what_it_needs_elsewhere(repo):
    write_rules('allow = ["rex:open", "git checkout"]\n')

    def saved(command):
        return permissions._saved(rex._pane_action("Open?", "rex:open", "panes", "open", "it", command))
    assert saved("git checkout main") and not saved("git checkout -- a.py")


# --- Who answered ---

def test_the_log_says_who_gave_each_answer(live, repo, monkeypatch):
    monkeypatch.delenv(SESSION_ENV, raising=False)      # set when an agent runs the tests
    # A kept question's answer wakes it with a message, which asks nothing
    worker = chat_as(WORKER, BOSS, lambda text: str(text == "touch a.txt" and shell._approve(text)))
    task = worker.tasks.current

    def boss(id, **how):
        with with_session_context(BOSS, 1, str(repo)):
            assert not answer_session(WORKER, id, **how).startswith(("Error", "Not accepted"))

    def typed(id, tty, session=""):
        with monkeypatch.context() as patched:
            patched.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: tty))
            if session:
                patched.setenv(SESSION_ENV, session)
            assert answer_question(WORKER, id, "yes") == 0

    def viewer(id):
        connection = AttachConnection(WORKER)
        connection.answer(id, "yes")
        connection.close()
    coordinator = f"session:{BOSS}"
    ways = [        # a number is how many questions were kept for later
        ("pane", lambda id: answer_here(worker, "yes"), "person"), ("attach", viewer, "person"),
        ("answer_session", lambda id: boss(id, answer="yes"), coordinator),
        ("terminal", lambda id: typed(id, True), "person"), ("script", lambda id: typed(id, False), "unknown"),
        ("from above", lambda id: typed(id, True, BOSS), coordinator),
        ("passed up", lambda id: (boss(id, pass_up=True), answer_here(worker, "yes")), "person"),
        (1, lambda id: boss(id, answer="yes"), coordinator), (1, lambda id: answer_here(worker, "yes"), "person"),
        (2, lambda id: boss(id, answer="yes to all"), coordinator), (2, lambda id: answer_here(worker, "yes to all"), "person")]

    async def main():
        async with running(worker):
            for way, answer, by in ways:
                done = len(decisions())
                if isinstance(way, str):
                    ask(worker, "touch a.txt")
                else:
                    with with_inbox(task.inbox), unattended():
                        assert all(shell._approve(f"touch {done}-{n}.txt") for n in range(way))
                await until(lambda: task.questions and the_question(worker)["id"] in pending_ids())
                await asyncio.to_thread(answer, the_question(worker)["id"])
                expected = [by] if isinstance(way, str) else [None] * way + [by] * way     # asked, then answered
                await until(lambda: len(decisions()) == done + len(expected) and not worker._textual_app._focused_task_busy())
                assert [e.get("answered_by") for e in decisions()[done:]] == expected, way
    asyncio.run(main())


def test_the_line_by_line_chat_says_who_typed_the_answer(repo, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    chat = make_chat(lambda text: str(shell._approve(text)))
    # Not in the full-screen chat: `modulus runs resume` in a terminal, or a chat with its input or output in a pipe
    for count, (interactive, tty, session, by) in enumerate([
            (True, True, "", "person"), (False, True, "", "person"), (False, False, "", "unknown"),
            (True, True, BOSS, f"session:{BOSS}"), (False, True, BOSS, f"session:{BOSS}"), (False, False, BOSS, f"session:{BOSS}")], 1):
        chat.interactive = interactive
        monkeypatch.setenv(SESSION_ENV, session)
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda tty=tty: tty, readline=lambda: "yes\n"))
        chat.send("touch a.txt")
        assert decisions()[-1]["answered_by"] == by and len(decisions()) == count, (interactive, tty, session)


# --- Rules the log suggests ---


def patterns(lines, **more):
    return [(s.pattern, s.count, s.workspace) for s in suggestions(lines, **more)]


THRICE = [decision(session="s1"), decision(session="s1"), decision(session="s2")]


def test_what_the_person_always_allows_is_suggested():
    assert patterns(THRICE) == [("make x", 3, "/srv/project")]
    assert patterns([*THRICE, decision(workspace="/srv/other")]) == [("make x", 4, None)]
    # One session, on two days
    old = time.time() - 3 * 86400
    assert patterns([decision(), decision(), decision(at=old)]) == [("make x", 3, "/srv/project")]


@pytest.mark.parametrize("lines", [
    THRICE[:2], [decision()] * 3,                                                 # too few, or all at once
    [*THRICE, decision(person="no")], [*THRICE, decision(person="other")],        # declined once
    [{**d, "hard_limit": True} for d in THRICE], [{**d, "destructive": True} for d in THRICE],
    [{**d, "answered_by": "session:boss"} for d in THRICE], [{**d, "answered_by": "unknown"} for d in THRICE],
    [{k: v for k, v in d.items() if k != "answered_by"} for d in THRICE],        # from before the log said who
    [*THRICE, decision(person="no", answered_by="session:boss")],                # a coordinator's no still counts
    [{**d, "lasting": False} for d in THRICE], [{**d, "keys": ["python3"]} for d in THRICE],
    [{**d, "keys": ["deploy <redacted>"]} for d in THRICE], [{**d, "person": None} for d in THRICE],
])
def test_what_isnt_suggested(lines):
    assert patterns(lines) == []


def test_what_a_rule_covers_isnt_suggested():
    assert patterns(THRICE, covered=lambda pattern, workspace: pattern == "make x" and workspace == "/srv/project") == []


def test_suggested_rules_are_listed_and_one_is_saved_only_when_chosen(repo, approvals_chat):
    write_log([{**d, "workspace": str(repo.resolve())} for d in THRICE]
              + [{**decision("npm install", f"s{i}"), "workspace": f"/srv/w{i}"} for i in range(4)]
              + [{**decision("cargo add", f"s{i}"), "workspace": "/srv/elsewhere"} for i in range(4)])
    said = approvals_chat("/permissions suggest")
    assert "1. npm install allowed 4 times, in 4 sessions (for every project)" in said
    assert f"2. make x allowed 3 times, in 2 sessions (for {repo.name})" in said and "cargo" not in said
    assert not saved_rules.user_rules_file().exists()
    assert "from 1 to 2" in approvals_chat("/permissions allow 3") and "takes <n>" in approvals_chat("/permissions allow")
    assert not saved_rules.user_rules_file().exists()

    assert "Saved: `make x`" in approvals_chat("/permissions allow 2")
    saved = tomllib.loads(saved_rules.user_rules_file().read_text())
    assert saved == {"workspace": {str(repo.resolve()): {"allow": ["make x"]}}}
    with asking(lambda q, c: pytest.fail("asked")):
        assert shell._approve("make x -j4") is None
    assert "make x" not in approvals_chat("/permissions suggest")


def test_the_question_says_when_a_rule_would_save_it(repo):
    write_log([{**d, "workspace": str(repo.resolve())} for d in THRICE])
    details = []

    def person(question, choices):
        from modulus.core.resources.human import question_info
        details.append((question, question_info()["approval"].get("hint")))
        assert batch_item() is not None
        return Answer("no", PERSON)
    hint = "You've allowed this 3 times: 'yes, always' saves a rule for `make x`"
    with asking(person):
        shell._approve("make x -j2")
        assert details[0][0].endswith(f"\n\n{hint}") and details[0][1] == hint
        # That was a no: it isn't suggested any more
        shell._approve("make x -j2")
        shell._approve("make y")
    assert [bool(h) for _, h in details] == [True, False, False]


def test_insights_lists_the_suggested_rules(tmp_path, monkeypatch):
    (tmp_path / "modulus.toml").write_text("[vars]\n")
    monkeypatch.chdir(tmp_path)
    write_log([*THRICE, *(decision("npm install", f"s{i}") for i in range(4))])
    saved_rules.user_rules_file().write_text('[workspace."/srv/project"]\nallow = ["npm install"]\n')
    text = CliRunner().invoke(cli, ["insights"]).output
    assert "make x   3 times, in 2 sessions, all in project" in text and "npm install" not in text
    listed = json.loads(CliRunner().invoke(cli, ["insights", "--json"]).output)["approvals"]["suggested_rules"]
    assert listed == [{"pattern": "make x", "count": 3, "sessions": 2, "days": 1, "workspace": "/srv/project"}]
