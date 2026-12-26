# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""How far an answer to an approval reaches: which projects, which commands, how often, and what the log makes of it."""

import contextvars
import json
import time
import tomllib

import pytest

from modulus.core.resources.human import ALL_SESSION, BatchedAnswer, asking, batch_answers, unattended
from modulus.core.resources.human import batch_item as current_batch_item
from modulus.core.resources.inbox import TaskInbox, with_inbox
from tests.test_approvals import (  # noqa: F401  (chat is a fixture)
    SESSION,
    answers,
    chat,
    decision,
    log,
    permissions,
    shell,
    state,
    write_log,
)
from tests.test_session_bus import make_chat

HERE = "yes, always in this workspace"
EVERYWHERE = "yes, always in every project"


@pytest.fixture(autouse=True)
def ask_mode(monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    monkeypatch.setattr(permissions, "_listed", {})


def never(question, choices):
    pytest.fail(f"asked: {question}")


def saved_rules():
    file = permissions._user_file()
    return tomllib.loads(file.read_text()) if file.exists() else {}


def home_project(monkeypatch):
    """Run in the home project's folder, as `modulus` does without a project of its own."""
    folder = permissions._user_file().parent
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(folder)


def another_project(tmp_path, monkeypatch, name="other"):
    folder = tmp_path / "elsewhere" / name
    folder.mkdir(parents=True)
    monkeypatch.setenv("CODE_WORKSPACE", str(folder))
    state._approved.clear()
    return folder


# --- 1. Which projects "yes, always" is for ---

@pytest.mark.parametrize("said, everywhere", [(HERE, False), (EVERYWHERE, True), ("yes, always", False)])
def test_always_says_which_projects_it_is_for_and_saves_that(repo, tmp_path, monkeypatch, said, everywhere):
    home_project(monkeypatch)
    asked = []

    def person(question, choices):
        asked.append(choices)
        return next((c for c in choices if c.startswith(f"{said}: ")), said)
    with asking(person):
        assert shell.run_command("mkdir a.d").startswith("exit code 0")
    covers = "`mkdir` with any arguments"
    # The widest is last, so the number for "no" stays what it was
    assert asked == [["yes", f"{SESSION}: {covers}", f"{HERE}: {covers}", "no", f"{EVERYWHERE}: {covers}"]]
    assert saved_rules() == ({"allow": ["mkdir"]} if everywhere
                             else {"workspace": {str(repo.resolve()): {"allow": ["mkdir"]}}})
    state._approved.clear()
    with asking(never):
        assert shell._approve("mkdir b.d") is None
    another_project(tmp_path, monkeypatch)
    person, again = answers("no")
    with asking(person):
        assert (shell._approve("mkdir c.d") is None) is everywhere and len(again) == (0 if everywhere else 1)


def test_a_folder_allowed_for_this_workspace_is_honoured_when_modulus_runs_in_another_project(
        repo, tmp_path, monkeypatch):
    """Rules about folders count only from the person's own file, so that's where they're saved."""
    project = tmp_path / "installed"
    project.mkdir()
    monkeypatch.chdir(project)
    outside = tmp_path / "notes"
    outside.mkdir()
    action = permissions.path_action("write", outside / "a.md")
    with asking(answers(HERE)[0]):
        assert permissions.permit(action) is None
    state._approved.clear()
    with asking(never):
        assert permissions.permit(action) is None
    assert not (project / "permissions.toml").exists()


# --- 2. Session answers, deny rules, secrets and destructive commands ---

UNSPLIT = "touch $(cat names)"


def test_a_deny_rule_refuses_what_was_allowed_for_the_session(repo):
    with asking(answers(SESSION)[0]):
        assert shell._approve(UNSPLIT) is None and shell.command_is_safe(UNSPLIT)
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('deny = ["touch"]\n')
    with asking(never):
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
    with asking(never):
        assert shell._approve(command) is None
    refuse, again = answers("no")
    with asking(refuse):
        assert all(shell._approve(other) for other in others) and len(again) == len(others)


def test_a_destructive_command_in_a_pane_is_remembered_only_as_its_exact_text(repo):
    from code_tools import rex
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
    assert len(asked) == 2 and not state._approved and not saved_rules()


def test_an_ordinary_command_in_the_same_batch_is_still_remembered(repo):
    def person(question, choices):
        [own] = batch_answers(ALL_SESSION, [current_batch_item()]) or []
        return own
    with asking(person):
        assert shell._approve("touch a.txt") is None and shell._approve("rm a.txt") is None
    assert state._approved == {"touch"}


def test_a_hard_limit_is_never_put_with_others(repo):
    items = []

    def person(question, choices):
        items.append(current_batch_item())
        return BatchedAnswer("yes, for this session")
    with asking(person):
        shell._approve("git reset --hard")
        shell._approve("git reset --hard")
        permissions.permit(permissions.secrets_action(".env"))
    assert items == [None] * 3 and not state._approved


def test_with_no_person_it_is_declined_with_the_reason(repo):
    with pytest.raises(ValueError, match="no one can approve it here.*The person can allow it with"):
        shell.run_command("touch a.txt")
    with pytest.raises(ValueError, match="no one can approve it here"):
        shell.run_command("rm a.txt")
    assert not (repo / "a.txt").exists() and [e["outcome"] for e in log()] == ["declined"] * 2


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
    state._approved.add("make")
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('allow = ["make"]\n')
    person, asked = answers("yes, always")       # typed: it isn't offered
    with asking(person):
        assert shell._approve(f"{setting} make") is None
    assert len(asked) == 1 and not any(c.startswith("yes, always") for c in asked[0][1])
    assert saved_rules() == {"allow": ["make"]}


@pytest.mark.parametrize("rule, covered, asks", [
    ("export", "export FOO=1 && make", "export PATH=/tmp/evil && pytest"),
    ("export", "export FOO=1 && make", "export FOO=1 LD_PRELOAD=./x.so && make"),
    ("env", "env FOO=1 make", "env LD_PRELOAD=./x.so make"), ("env", "env FOO=1 make", "env -i LD_PRELOAD=./x.so make"),
    ("export PATH=/opt/x", "export PATH=/opt/x && make", "export PATH=/tmp/evil && make"),
])
def test_a_saved_rule_doesnt_cover_a_setting_it_doesnt_name(repo, rule, covered, asks):
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f'allow = ["make", "{rule}"]\n')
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
    state._approved.add(program)
    with asking(never):
        assert shell._approve(command) is None
        state._approved.clear()
        file = permissions._user_file()
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f'allow = ["{program}"]\n')
        assert shell._approve(command) is None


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


def test_allow_n_takes_only_a_number_from_the_list_that_was_shown(repo, tmp_path, monkeypatch, chat):  # noqa: F811
    write_log(thrice(repo.resolve()))
    assert "/permissions suggest" in chat("/permissions allow 1") and not saved_rules()
    assert "1. make x" in chat("/permissions suggest")
    # What's in the log by now doesn't change what 1 was
    write_log(thrice(repo.resolve(), "npm install") * 2 + thrice(repo.resolve()))
    other = another_project(tmp_path, monkeypatch)
    write_log(thrice(repo.resolve()) + thrice(other, "npm install"))
    assert "/permissions suggest" in chat("/permissions allow 1") and not saved_rules()
    monkeypatch.setenv("CODE_WORKSPACE", str(repo))
    assert "Saved: `make x`" in chat("/permissions allow 1")
    chat("/new")
    assert "/permissions suggest" in chat("/permissions allow 1")


def test_two_projects_with_the_same_folder_name_dont_share_counts(repo, tmp_path, monkeypatch, chat):  # noqa: F811
    twin = another_project(tmp_path, monkeypatch, repo.name)
    write_log(thrice(repo.resolve()))
    assert "No rules to suggest" in chat("/permissions suggest")
    write_log([*thrice(repo.resolve())[1:], decision(session="s3", workspace=str(twin.resolve()))])
    assert "(for every project)" in chat("/permissions suggest")
    # Logs from before the path was in them say only the name: whose approval it was isn't known
    write_log(thrice(repo.name))
    assert "No rules to suggest" in chat("/permissions suggest")
    with asking(answers("yes")[0]):
        shell._approve("touch a")
    assert log()[-1]["workspace"] == str(twin.resolve())


def test_a_key_with_a_password_in_it_is_never_suggested(repo, monkeypatch):
    with asking(answers("yes")[0]):
        for _ in range(4):
            shell._approve("deploy --password hunter")
    lines = [{**line, "session": f"s{i}"} for i, line in enumerate(log())]
    assert all(line["keys"] == ["deploy <redacted>"] and line["lasting"] for line in lines)
    write_log(lines)
    assert permissions.suggested() == []


@pytest.mark.parametrize("broken", [
    b"\xff\xfe\x00 not json\n", b'{"at": 1e300, "outcome": "allowed", "person": "yes", "keys": ["make x"]}\n',
    b'{"at": NaN, "outcome": "allowed", "person": "yes", "keys": ["make x"]}\n', b"[" * 100_000 + b"\n",
    b'{"at": 1, "outcome": 3, "person": 4, "keys": [[], {}], "session": {}}\n',
])
def test_a_broken_log_doesnt_break_a_question_or_the_suggestions(repo, broken):
    write_log(thrice(repo.resolve()))
    with permissions.decisions_file().open("ab") as file:
        file.write(broken)
    refuse, asked = answers("no")
    with asking(refuse):
        assert "declined" in (shell._approve("make x") or "")
    assert "You've allowed this" in asked[0][0]


def test_anything_wrong_with_the_suggestions_leaves_the_question(repo, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(permissions, "suggestions", broken)
    refuse, asked = answers("no")
    with asking(refuse):
        assert "declined" in (shell._approve("make x") or "") and len(asked) == 1


def test_a_question_reads_only_the_end_of_a_long_log(repo, monkeypatch):
    from modulus.core import insights
    line = json.dumps(decision("cargo add", "old", workspace="/srv/app")) + "\n"
    file = permissions.decisions_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(line * (4 * permissions._HINT_LOG_BYTES // len(line))
                    + "".join(json.dumps(d) + "\n" for d in thrice(repo.resolve())))
    parsed = []
    loads = json.loads
    monkeypatch.setattr(insights.json, "loads", lambda text: parsed.append(len(text)) or loads(text))
    refuse, asked = answers("no")
    started = time.monotonic()
    with asking(refuse):
        shell._approve("make x")
    assert sum(parsed) <= permissions._HINT_LOG_BYTES and "You've allowed this 3 times" in asked[0][0]
    assert time.monotonic() - started < 10
