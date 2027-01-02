# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""How far an answer to an approval reaches: which projects, which commands, how often, and what the log makes of it."""

import asyncio
import contextvars
import json
import sys
import time
import tomllib
from types import SimpleNamespace

import pytest
from code_tools import state, web
from code_tools.approvals import decision_log, paths, permissions, rule_commands
from code_tools.approvals.saved_rules import user_rules_file
from code_tools.coordination import claude_sessions, ownership, rex, sending
from code_tools.editing import files

from modulus.core.resources.human import (
    ALL_SESSION,
    PERSON,
    Answer,
    BatchedAnswer,
    asking,
    batch_answers,
    pick,
    unattended,
)
from modulus.core.resources.human import batch_item as current_batch_item
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.sessions.bus import SESSION_ENV, AttachConnection
from tests.support.approvals import SESSION, answers, decision, decisions, never_asked, write_log, write_rules
from tests.support.sessions import make_chat, running
from tests.support.tool_parts import shell
from tests.support.waiting import wait_for

HERE = "yes, always in this workspace"
EVERYWHERE = "yes, always in every project"


pytestmark = pytest.mark.usefixtures("ask_mode")


def saved_rules():
    file = user_rules_file()
    return tomllib.loads(file.read_text()) if file.exists() else {}


def home_project(monkeypatch):
    """Run in the home project's folder, as `modulus` does without a project of its own."""
    folder = user_rules_file().parent
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(folder)


def another_project(tmp_path, monkeypatch, name="other"):
    folder = tmp_path / "elsewhere" / name
    folder.mkdir(parents=True)
    monkeypatch.setenv("CODE_WORKSPACE", str(folder))
    state.approved_keys.clear()
    return folder


# --- 1. Which projects "yes, always" is for ---

@pytest.mark.parametrize("said, everywhere", [(HERE, False), (EVERYWHERE, True), ("yes, always", False)])
def test_always_says_which_projects_it_is_for_and_saves_that(repo, tmp_path, monkeypatch, said, everywhere):
    home_project(monkeypatch)
    elsewhere = {"/somewhere": {"allow": ["make"]}}
    write_rules('# mine\n[workspace."/somewhere"]\nallow = ["make"]\n')
    asked = []

    def person(question, choices):
        asked.append(choices)
        return Answer(next((c for c in choices if c.startswith(f"{said}: ")), said), PERSON)
    with asking(person):
        assert shell.run_command("mkdir a.d").startswith("exit code 0")
    covers = "`mkdir` with any arguments"
    # The widest is last, so the number for "no" stays what it was
    assert asked == [["yes", f"{SESSION}: {covers}", f"{HERE}: {covers}", "no", f"{EVERYWHERE}: {covers}"]]
    assert saved_rules() == ({"allow": ["mkdir"], "workspace": elsewhere} if everywhere
                             else {"workspace": {**elsewhere, str(repo.resolve()): {"allow": ["mkdir"]}}})
    assert "# mine" in user_rules_file().read_text()
    state.approved_keys.clear()
    with asking(never_asked):
        assert shell._approve("mkdir b.d") is None
    other = another_project(tmp_path, monkeypatch)
    for folder in (user_rules_file().parent, other):        # the code agent installed in a project runs from there
        monkeypatch.chdir(folder)
        person, again = answers("no")
        with asking(person):
            assert (shell._approve("mkdir c.d") is None) is everywhere and len(again) == (0 if everywhere else 1)
            # The rule covers more arguments than the command had, and the choices say so
            assert everywhere or shell._approve("mkdir") and again[1][1] == [
                "yes", f"{SESSION}: `mkdir`", f"{HERE}: {covers}", "no", f"{EVERYWHERE}: {covers}"]
        assert not shell.command_is_safe("make")     # a rule for one workspace stays there


def test_a_folder_allowed_for_this_workspace_is_honoured_when_modulus_runs_in_another_project(
        repo, tmp_path, monkeypatch):
    """Rules about folders count only from the person's own file, so that's where they're saved."""
    project = tmp_path / "installed"
    project.mkdir()
    monkeypatch.chdir(project)
    outside = tmp_path / "notes"
    outside.mkdir()
    action = paths.path_action("write", outside / "a.md")
    with asking(answers(HERE)[0]):
        assert permissions.permit(action) is None
    state.approved_keys.clear()
    with asking(never_asked):
        assert permissions.permit(action) is None
    assert not (project / "permissions.toml").exists()


# --- 2. Session answers, deny rules, secrets and destructive commands ---

UNSPLIT = "touch $(cat names)"


def test_a_deny_rule_refuses_what_was_allowed_for_the_session(repo):
    with asking(answers(SESSION)[0]):
        assert shell._approve(UNSPLIT) is None and shell.command_is_safe(UNSPLIT)
    write_rules('deny = ["touch"]\n')
    with asking(never_asked):
        with pytest.raises(ValueError, match="forbids this command"):
            shell.run_command(UNSPLIT)
        assert "forbids this command" in (shell._approve(UNSPLIT) or "")


def test_secrets_are_asked_about_each_time_whatever_the_session_allows(repo):
    (repo / ".env").write_text("TOKEN=abc\n")
    command = "cp .env copy.txt"
    person, asked = answers(SESSION)
    with asking(person):
        shell._approve(command)
        assert asked[0][1] == ["yes", f"{SESSION}: only this exact command", "no"]
        asked.clear()
        with pytest.raises(ValueError, match="may hold secrets"), asking(lambda q, c: asked.append((q, c)) or "no"):
            shell.run_command(command)
    assert [choices for _, choices in asked] == [["yes", "no"]]
    refuse, again = answers("no")
    with asking(refuse):
        assert shell._approve("cp .env other.txt") and len(again) == 1


@pytest.mark.parametrize("command, others", [
    ("rm -rf build > log", ["rm -rf build", "rm -rf build > other", "rm -rf dist > log", "rm -rf build dist > log"]),
    ("rm a.txt", ["rm b.txt", "rm a.txt b.txt"]), ("kill 123", ["kill 124"]),
    ("touch a && rm b", ["rm b", "touch a && rm c"]), ("ssh h rm x", ["ssh h rm y"]),
])
def test_a_destructive_command_is_remembered_only_as_its_exact_text(repo, command, others):
    person, asked = answers(SESSION)
    with asking(person):
        assert shell._approve(command) is None
    assert asked[0][1] == ["yes", f"{SESSION}: only this exact command", "no"]
    with asking(never_asked):
        assert shell._approve(command) is None
    refuse, again = answers("no")
    with asking(refuse):
        assert all(shell._approve(other) for other in others) and len(again) == len(others)


def test_a_destructive_command_in_a_pane_is_remembered_only_as_its_exact_text(repo):
    person, asked = answers(SESSION)
    with asking(person):
        assert permissions.permit(rex.open_action("rm a.txt", "right")) is None
        assert permissions.permit(rex.open_action("rm a.txt", "right")) is None
        assert len(asked) == 1 and not any(c.startswith("yes, always") for c in asked[0][1])
        assert permissions.permit(rex.open_action("rm b.txt", "right")) is None and len(asked) == 2


@pytest.mark.parametrize("said", [ALL_SESSION, SESSION, "yes, always"])
@pytest.mark.parametrize("command", ["rm -rf build > log", "cp .env copy.txt"])
def test_an_answer_to_several_never_makes_a_destructive_or_secret_one_repeat(repo, command, said):
    asked = []

    def person(question, choices):
        item = current_batch_item()
        assert item is not None and item.session is None and "for the session" not in item.line
        asked.append(question)
        [own] = batch_answers(said, [item]) or []
        return own
    with asking(person):
        assert shell._approve(command) is None and shell._approve(command) is None
    assert len(asked) == 2 and not state.approved_keys and not saved_rules()


def test_an_ordinary_command_in_the_same_batch_is_still_remembered(repo):
    def person(question, choices):
        [own] = batch_answers(ALL_SESSION, [current_batch_item()]) or []
        return own
    with asking(person):
        assert shell._approve("touch a.txt") is None and shell._approve("rm a.txt") is None
    assert state.approved_keys == {"touch"}


@pytest.mark.parametrize("said", [SESSION, "yes, always"])      # typed: neither is offered
def test_a_hard_limit_is_never_put_with_others_or_remembered(repo, said):
    items = []

    def person(question, choices):
        items.append(current_batch_item())
        return BatchedAnswer(said)
    with asking(person):
        assert shell._approve("git reset --hard") is None and shell._approve("git reset --hard") is None
        permissions.permit(paths.secrets_action(".env"))
    assert items == [None] * 3 and not state.approved_keys and not saved_rules()


def test_with_no_person_it_is_declined_with_the_reason(repo):
    with pytest.raises(ValueError, match="no one can approve it here.*The person can allow it with"):
        shell.run_command("touch a.txt")
    with pytest.raises(ValueError, match="no one can approve it here"):
        shell.run_command("rm a.txt")
    assert not (repo / "a.txt").exists() and [e["outcome"] for e in decisions()] == ["declined"] * 2


# --- 3. Settings in front of a program ---

def test_a_setting_that_changes_what_runs_is_allowed_only_as_it_is(repo):
    person, asked = answers(SESSION)
    with asking(person):
        assert shell._approve("LD_PRELOAD=./x.so make") is None
    assert not any(c.startswith("yes, always") for c in asked[0][1])
    refuse, again = answers("no")
    others = ["LD_PRELOAD=./other.so make", "BASH_ENV=evil make", "PATH=/tmp/evil:$PATH make", "make",
              "BASH_ENV=1 make", "PYTHONPATH=/tmp/evil make"]
    with asking(refuse):
        assert all(shell._approve(other) for other in others) and len(again) == len(others)


@pytest.mark.parametrize("setting", [
    "LD_PRELOAD=./x.so", "DYLD_INSERT_LIBRARIES=x", "BASH_ENV=1", "ENV=x", "PATH=/opt/x:$PATH", "PYTHONPATH=lib",
    "PYTHONSTARTUP=x.py", "NODE_OPTIONS='-r ./x.js'", "GIT_SSH_COMMAND=x", "GIT_PAGER=x", "PYTEST_ADDOPTS='-p x'",
    "GOFLAGS=-toolexec=x", "CC=x", "MAKEFLAGS=x", "export LD_PRELOAD=./x.so &&", "env LD_PRELOAD=./x.so",
    "env -i LD_PRELOAD=./x.so",
])
def test_always_isnt_offered_with_a_setting_that_changes_what_runs(repo, setting):
    state.approved_keys.add("make")
    write_rules('allow = ["make"]\n')
    person, asked = answers("yes, always")       # typed: it isn't offered
    with asking(person):
        assert shell._approve(f"{setting} make") is None and shell._approve(f"{setting} make --fast") is None
    assert len(asked) == (2 if setting.startswith("env -i") else 1)      # that one is remembered only as it is
    assert not any(c.startswith("yes, always") for _, choices in asked for c in choices)
    assert saved_rules() == {"allow": ["make"]}


@pytest.mark.parametrize("rule, covered, asks", [
    ("export", "export FOO=1 && make", "export PATH=/tmp/evil && pytest"),
    ("export", "export FOO=1 && make", "export FOO=1 LD_PRELOAD=./x.so && make"),
    ("env", "env FOO=1 make", "env LD_PRELOAD=./x.so make"), ("env", "env FOO=1 make", "env -i LD_PRELOAD=./x.so make"),
    ("export PATH=/opt/x", "export PATH=/opt/x && make", "export PATH=/tmp/evil && make"),
])
def test_a_saved_rule_doesnt_cover_a_setting_it_doesnt_name(repo, rule, covered, asks):
    write_rules(f'allow = ["make", "{rule}"]\n')
    refuse, asked = answers("no")
    with asking(refuse):
        assert shell._approve(covered) is None and not asked
        assert shell._approve(asks) and len(asked) == 1


@pytest.mark.parametrize("command, program", [
    ("FOO=1 make", "make"), ("CI=1 scripts/check.sh", "check.sh"), ("DEBUG=true CI=1 make -j4", "make"),
    ("MODULUS_UPDATE_GOLDENS=1 pytest -q tests/test_x.py", "pytest"),
])
def test_a_harmless_setting_is_covered_by_an_answer_or_a_rule_for_the_program(repo, command, program):
    refuse, asked = answers("no")
    with asking(refuse):
        assert shell._approve(command)
    assert f"{SESSION}: `{program}" in asked[0][1][1]
    state.approved_keys.add(program)
    with asking(never_asked):
        assert shell._approve(command) is None
        state.approved_keys.clear()
        write_rules(f'allow = ["{program}"]\n')
        assert shell._approve(command) is None


# --- Each kind of action: a choice it offers is that choice, however it's worded ---

def asked_by(monkeypatch, module, call):
    """The action a tool of `module` asks about."""
    actions = []
    with monkeypatch.context() as patched, with_inbox(TaskInbox(lambda text: None)):
        patched.setattr(module, "permit", lambda action: actions.append(action) or "no")
        call(patched)
    [action] = actions
    return action


def listening(repo, monkeypatch):
    return asked_by(monkeypatch, claude_sessions, lambda patched: claude_sessions.listen_for_claude("Helper"))


def files_without_git(repo, monkeypatch):
    def edit(patched):
        patched.setattr(files, "is_git", lambda: False)
        patched.setattr(files, "edits_allowed", {})
        with pytest.raises(ValueError):
            files._may_edit(repo / "new.txt", creating=True)
    return asked_by(monkeypatch, files, edit)


def anothers_file(repo, monkeypatch):
    owner = {"session_id": "0123abcd", "name": "Docs", "tasks": [{"files": ["docs/*.md"]}]}
    (repo / "docs").mkdir(exist_ok=True)

    def edit(patched):
        patched.setattr(ownership, "_coordinator_and_me", lambda: ("boss", "me"))
        patched.setattr(ownership, "_owners", lambda repository, coordinator: {"0123abcd": owner})
        ownership.permit_edit(repo.resolve() / "docs" / "a.md", lambda: "+new")
    return asked_by(monkeypatch, ownership, edit)


def message(kind, target, named, **more):
    return sending.message_action(kind, target, named, "/work", "please review", **more)


def page(repo, monkeypatch):
    return web.fetch_action("https://example.com/x", "example.com")


def pane(action, *args):
    return getattr(rex, action)(*args)


KINDS = {
    "command": lambda repo, _: shell.command_action("touch a.txt && mkdir b.d"),
    "exact command": lambda repo, _: shell.command_action("rm a.txt"),
    "folder": lambda repo, _: paths.path_action("write", repo.parent / "notes" / "a.md"),
    "files without git": files_without_git,
    "another worker's file": anothers_file,
    "site": page,
    "new pane": lambda repo, _: pane("open_action", "touch a.txt", "right"),
    "other pane": lambda repo, _: pane("send_action", "block:1", "touch a.txt"),
    "session": lambda repo, _: message("session", "0123abcd", 'session 0123abcd ("Docs: Part B")'),
    "Claude session": lambda repo, _: message("claude", "one", 'Claude Code session "Docs" (pid 12)'),
    "unnamed Claude session": lambda repo, _: message("claude", "/tmp/12.sock", "Claude Code session pid 12", lasting=False),
    "listening": listening,
}


@pytest.fixture(params=KINDS)
def action(request, repo, tmp_path, monkeypatch):
    home_project(monkeypatch)
    (repo.parent / "notes").mkdir(exist_ok=True)
    return KINDS[request.param](repo, monkeypatch)


def remembered(repo, action, choice):
    """What a choice says is kept: the session's grants, and the saved rules."""
    keys = list(action.keys)
    if choice.startswith(EVERYWHERE):
        return set(keys), {"allow": keys}
    if choice.startswith(HERE):
        return set(keys), {"workspace": {str(repo.resolve()): {"allow": keys}}}
    return set(keys) if choice.startswith(SESSION) or (choice == "yes" and action.yes_lasts) else set(), {}


def forget():
    state.approved_keys.clear()
    user_rules_file().unlink(missing_ok=True)


def test_each_choice_an_action_offers_does_what_it_says(repo, action):
    choices = permissions._choices(action)
    assert action.keys and len(choices) >= 3
    for number, choice in enumerate(choices, 1):
        # As the terminal gives it, from a number (`answer_session` too), and typed in capitals
        for said in (choice, pick(str(number), choices), f" {choice.upper()} "):
            forget()
            with asking(lambda question, offered, said=said: Answer(said, PERSON)):
                refused = permissions.permit(action)
            assert (refused is None) is (choice != "no"), (said, refused)
            assert (set(state.approved_keys), saved_rules()) == remembered(repo, action, choice), said


def test_each_choice_counts_for_a_question_that_waited(repo, action):
    for choice in permissions._choices(action):
        forget()
        got = []
        box = TaskInbox(got.append)
        with with_inbox(box), unattended():
            assert "not done" in (permissions.permit(action) or "")
            [kept] = box.kept_questions()
            assert choice in (kept.choices or [])
            contextvars.Context().run(box.answer_question, kept.id, Answer(choice, PERSON))
            assert ("allowed this" in got[-1]) is (choice != "no"), got
            kept_for_later = remembered(repo, action, choice)
            assert (set(state.approved_keys), saved_rules()) == kept_for_later
            # A plain yes is for one try, and is used by it
            assert box.use_allowed(permissions.action_identity(action)) is (choice == "yes" and not kept_for_later[0])


def test_each_choice_counts_in_a_batch(repo, action):
    items = []

    def person(said):
        def answer(question, choices):
            items.append(current_batch_item())
            [own] = batch_answers(Answer(said, PERSON), items[-1:]) or []
            return own
        return answer
    once = bool(action.destructive)
    for said, choice in [*((c, c) for c in permissions._choices(action)), (ALL_SESSION, SESSION)]:
        forget()
        with asking(person(said)):
            assert (permissions.permit(action) is None) is (choice != "no"), said
        kept = (set(), {}) if once else remembered(repo, action, choice)
        assert (set(state.approved_keys), saved_rules()) == kept, said
    assert all(items)


def test_words_that_only_begin_like_a_choice_stay_the_persons_own(action):
    choices = permissions._choices(action)
    longest = [c for c in choices if c not in ("yes", "no")]
    for said in [f"{SESSION}: but not for main", f"{HERE}: but not for main", f"{EVERYWHERE}: except this one",
                 f"{SESSION}: `touch` but not in docs", f"{SESSION}: only this exact command, and not on main",
                 f"{SESSION}: messages to someone else", "yes, and also delete the old one",
                 *(f"{choice}, but not for main" for choice in longest)]:
        with asking(lambda question, offered, said=said: said):
            refused = permissions.permit(action)
        assert refused and said in refused, said
        assert not state.approved_keys and not saved_rules()


@pytest.mark.parametrize("said, chosen", [
    (f"{SESSION}: `git add`, `git commit` with any arguments", SESSION),
    (f"{SESSION}: `git add` with any arguments, `ssh b: read-only commands`", SESSION),
    (f"{SESSION}: only this exact command", SESSION), (f"{HERE}: `make`", "yes, always"),
    (f"{EVERYWHERE}: `make` with any arguments", "yes, always"), ("yes, always: `make`", "yes, always"),
])
def test_a_choice_of_an_older_version_still_counts(repo, monkeypatch, said, chosen):
    """A question asked before an update can be answered after it, with choices this version words otherwise."""
    home_project(monkeypatch)
    with asking(answers(said)[0]):
        assert shell._approve("touch a.txt") is None
    assert decisions()[-1]["person"] == chosen and state.approved_keys == {"touch"}
    rule = {"allow": ["touch"]}
    assert saved_rules() == ({} if chosen == SESSION else rule if said.startswith(EVERYWHERE)
                             else {"workspace": {str(repo.resolve()): rule}})


def test_a_hard_limit_doesnt_take_a_choice_it_didnt_offer(repo):
    danger = shell.command_action("git reset --hard")
    with asking(answers(f"{SESSION}: messages to session 0123abcd")[0]):
        assert "said: yes, for this session" in (permissions.permit(danger) or "")


# --- 4. A yes to a question that waited ---

def test_a_yes_given_on_another_thread_counts_once_for_that_action(repo):
    box = TaskInbox(lambda text: None)
    with with_inbox(box), unattended():
        assert "not done" in (shell._approve("touch a.txt") or "")
        # The chat's thread has none of the request's context
        contextvars.Context().run(box.answer_question, box.kept_questions()[0].id, "yes")
        assert "not done" in (shell._approve("touch b.txt") or "")
        assert shell._approve("touch a.txt") is None
        assert "not done" in (shell._approve("touch a.txt") or "")


def test_new_drops_a_yes_that_wasnt_used(repo):
    made = make_chat()
    task = made.tasks.current
    box = made._ensure_task_inbox(task)
    with with_inbox(box), unattended():
        shell._approve("touch a.txt")
        box.answer_question(box.kept_questions()[0].id, "yes")
        made.handle("/new", task=task)
        assert "not done" in (shell._approve("touch a.txt") or "")


# --- 5 to 8. The log and what it suggests ---

def thrice(workspace, key="make x", **more):
    return [decision(key, session, workspace=str(workspace), **more) for session in ("s1", "s1", "s2")]


def test_allow_n_takes_only_a_number_from_the_list_that_was_shown(repo, tmp_path, monkeypatch, approvals_chat):
    write_log(thrice(repo.resolve()))
    assert "/permissions suggest" in approvals_chat("/permissions allow 1") and not saved_rules()
    assert "1. make x" in approvals_chat("/permissions suggest")
    # What's in the log by now doesn't change what 1 was
    write_log(thrice(repo.resolve(), "npm install") * 2 + thrice(repo.resolve()))
    other = another_project(tmp_path, monkeypatch)
    write_log(thrice(repo.resolve()) + thrice(other, "npm install"))
    assert "/permissions suggest" in approvals_chat("/permissions allow 1") and not saved_rules()
    monkeypatch.setenv("CODE_WORKSPACE", str(repo))
    assert "Saved: `make x`" in approvals_chat("/permissions allow 1")
    approvals_chat("/new")
    assert "/permissions suggest" in approvals_chat("/permissions allow 1")


@pytest.mark.parametrize("way", ["a script", "an agent's terminal", "modulus send in a terminal", "modulus attach"])
async def test_only_the_person_can_send_the_command_that_saves_a_rule(repo, live, monkeypatch, approvals_chat, way):
    from modulus.cli.commands.attach import send

    printed = []
    monkeypatch.setitem(send.__globals__, "_print_json", printed.append)
    monkeypatch.setenv("MODULUS_HOME", str(live))
    monkeypatch.chdir(live)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: way != "a script"))
    monkeypatch.setenv(SESSION_ENV, "b055" if way == "an agent's terminal" else "")
    write_log(thrice(repo.resolve()))
    chat, allow = make_chat(), "/permissions allow 1"
    [node] = approvals_chat.chat.deployment.config.nodes.values()
    chat.deployment.config.nodes["chat"].params["settings"] = node.params["settings"]
    async with running(chat):
        assert await asyncio.to_thread(send, chat.session_id, "/permissions suggest") == 0
        assert "1. make x" in printed.pop()["output"]
        if way == "modulus attach":
            connection = AttachConnection(chat.session_id)
            connection.send_input(1, allow)
            assert await wait_for(saved_rules)
            connection.close()
        else:
            refused = way != "modulus send in a terminal"
            assert await asyncio.to_thread(send, chat.session_id, allow) == int(refused)
            assert ("no rule was saved" in printed.pop().get("error", "")) == refused
            assert bool(saved_rules()) != refused


def test_two_projects_with_the_same_folder_name_dont_share_counts(repo, tmp_path, monkeypatch, approvals_chat):
    twin = another_project(tmp_path, monkeypatch, repo.name)
    write_log(thrice(repo.resolve()))
    assert "No rules to suggest" in approvals_chat("/permissions suggest")
    write_log([*thrice(repo.resolve())[1:], decision(session="s3", workspace=str(twin.resolve()))])
    assert "(for every project)" in approvals_chat("/permissions suggest")
    # Logs from before the path was in them say only the name: whose approval it was isn't known
    write_log(thrice(repo.name))
    assert "No rules to suggest" in approvals_chat("/permissions suggest")
    with asking(answers("yes")[0]):
        shell._approve("touch a")
    assert decisions()[-1]["workspace"] == str(twin.resolve())


def test_a_key_with_a_password_in_it_is_never_suggested(repo, monkeypatch):
    with asking(answers("yes")[0]):
        for _ in range(4):
            shell._approve("deploy --password hunter")
    lines = [{**line, "session": f"s{i}"} for i, line in enumerate(decisions())]
    assert all(line["keys"] == ["deploy <redacted>"] and line["lasting"] for line in lines)
    write_log(lines)
    assert rule_commands.suggested() == []


@pytest.mark.parametrize("broken", [
    b"\xff\xfe\x00 not json\n", b'{"at": 1e300, "outcome": "allowed", "person": "yes", "answered_by": "person", "lasting": true, "keys": ["make x"]}\n',
    b'{"at": NaN, "outcome": "allowed", "person": "yes", "answered_by": "person", "lasting": true, "keys": ["make x"]}\n',
    b"[" * 100_000 + b"\n", b'{"at": 1, "outcome": 3, "person": 4, "answered_by": [], "keys": [[], {}], "session": {}}\n',
])
def test_a_broken_log_doesnt_break_a_question_or_the_suggestions(repo, broken):
    write_log(thrice(repo.resolve()))
    with decision_log.decisions_file().open("ab") as file:
        file.write(broken)
    refuse, asked = answers("no")
    with asking(refuse):
        assert "declined" in (shell._approve("make x") or "")
    assert "You've allowed this" in asked[0][0]


def test_anything_wrong_with_the_suggestions_leaves_the_question(repo, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(rule_commands, "suggestions", broken)
    refuse, asked = answers("no")
    with asking(refuse):
        assert "declined" in (shell._approve("make x") or "") and len(asked) == 1


def test_a_question_reads_only_the_end_of_a_long_log(repo, monkeypatch):
    from modulus.core import insights
    line = json.dumps(decision("cargo add", "old", workspace="/srv/app")) + "\n"
    file = decision_log.decisions_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(line * (4 * rule_commands._HINT_LOG_BYTES // len(line))
                    + "".join(json.dumps(d) + "\n" for d in thrice(repo.resolve())))
    parsed = []
    loads = json.loads
    monkeypatch.setattr(insights.json, "loads", lambda text: parsed.append(len(text)) or loads(text))
    refuse, asked = answers("no")
    started = time.monotonic()
    with asking(refuse):
        shell._approve("make x")
    assert sum(parsed) <= rule_commands._HINT_LOG_BYTES and "You've allowed this 3 times" in asked[0][0]
    assert time.monotonic() - started < 10
