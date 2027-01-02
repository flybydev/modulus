# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What an answer counts for: which later action it covers, what is saved and read again, who may give it, and what the person
and the classifier are told before they answer. Actions are made here directly, so nothing is run.
"""
import pytest
from code_tools import state
from code_tools.approvals import permissions, rule_commands, saved_rules
from code_tools.approvals.actions import Action
from code_tools.approvals.paths import path_action, settings_action
from code_tools.approvals.permissions import permit

from modulus.core.resources.agent import ORIGIN_WORKSPACE, Agent
from modulus.core.resources.human import UNKNOWN, Answer, BatchedAnswer, asking, question_info, unattended
from modulus.core.resources.inbox import TaskInbox, with_inbox
from tests.support.approvals import (
    SESSION,
    Person,
    agent_with_shell,
    decision,
    mode,
    never_asked,
    says,
    write_log,
    write_rules,
)
from tests.support.fakes import tool_call
from tests.support.tool_parts import code, refused, shell


@pytest.fixture
def ask_mode(repo, monkeypatch):
    mode(monkeypatch, "ask")
    return repo


def _site(*names, **more):
    return Action("network", "Open it?", summary="open", keys=tuple(f"web: {name}" for name in names), in_workspace=False, **more)


def test_every_key_of_an_action_needs_a_yes(ask_mode):
    write_rules('allow = ["web: a.com"]\n')
    person = Person(SESSION, "no")
    with asking(person):
        assert permit(_site("b.com")) is None and permit(_site("a.com", "b.com")) is None
        assert "declined" in (permit(_site("a.com", "c.com")) or "")
    assert len(person.asked) == 2


def test_a_pane_whose_command_needs_a_yes_too_is_asked_about_again(ask_mode):
    typed = Action("terminal", "Type it?", summary="type", keys=("rex: block:1", "make x"), in_workspace=False)
    person = Person(SESSION, "no")
    with asking(person):
        assert permit(typed) is None and "declined" in (permit(typed) or "")


def test_a_yes_to_a_dangerous_action_covers_nothing_later(ask_mode):
    person = Person(SESSION, "no")
    with asking(person):
        assert permit(_site("a.com", danger="it can't be undone")) is None
        assert "declined" in (permit(_site("a.com")) or "")
    assert shell.command_action("git reset --hard").keys == ()


def test_a_yes_always_that_cant_be_saved_goes_ahead_and_holds_for_the_session(ask_mode, monkeypatch, capsys):
    def full(*_, **__):
        raise OSError("disk full")
    monkeypatch.setattr(permissions, "save_rule", full)
    with asking(Person("yes, always", "no")):
        assert permit(_site("a.com")) is None and permit(_site("a.com")) is None
    assert "couldn't be saved in permissions.toml: disk full" in capsys.readouterr().err


def test_a_rule_is_saved_once_in_a_file_that_says_what_it_is(repo):
    for _ in range(2):
        file = saved_rules.save_rule("make x", everywhere=True)
    text = file.read_text()
    assert text.startswith("# Commands the code agent may run without asking") and text.count("make x") == 1


def test_a_repositorys_rules_are_read_from_the_worktree_too_and_only_for_everyone_in_it(repo, tmp_path):
    """A repository can't know where it is checked out, so a table for one path isn't its to write."""
    origin = tmp_path / "origin"
    for root, text in (origin, f'[workspace."{origin}"]\nallow = ["make x"]\n'), (repo, 'deny = ["make y"]\n'):
        (root / ".modulus").mkdir(parents=True, exist_ok=True)
        (root / ".modulus" / "permissions.toml").write_text(text)
    token = ORIGIN_WORKSPACE.set(str(origin))
    try:
        assert saved_rules.all_rules() == ([], ["make y"])
    finally:
        ORIGIN_WORKSPACE.reset(token)


def test_what_makes_a_later_try_the_same_action(repo, tmp_path):
    write = path_action("write", tmp_path / "a.txt", "one")
    first = permissions.action_identity(write)
    assert first == permissions.action_identity(path_action("write", tmp_path / "a.txt", "one"))
    assert first != permissions.action_identity(path_action("write", tmp_path / "a.txt", "two"))
    token = ORIGIN_WORKSPACE.set(str(tmp_path / "another"))
    try:
        assert first != permissions.action_identity(write)
    finally:
        ORIGIN_WORKSPACE.reset(token)


def test_only_the_person_answers_what_is_theirs_alone(ask_mode):
    marked = []

    def person(question, choices):
        marked.append("person_only" in question_info())
        return "no"
    with asking(person):
        permit(_site("a.com"))
        permit(_site("a.com", person_only=True))
    assert marked == [False, True]


def test_an_answer_that_isnt_the_persons_saves_nothing_however_it_arrives(ask_mode, capsys):
    """Put now, kept for later, and in a batch: the last check, wherever an answer comes from."""
    for by in ("session:boss", UNKNOWN):
        for way in ("now", "kept", "batch"):
            said = Answer("yes, always in every project", by)
            got = []
            box = TaskInbox(got.append)
            with with_inbox(box), unattended() if way == "kept" else asking(
                    lambda *_, way=way, said=said: BatchedAnswer(said, said.by) if way == "batch" else said):
                refused = permit(_site("a.com"))
                if way == "kept":
                    box.answer_question(box.kept_questions()[0].id, said)
                    refused = None if "allowed this" in got[0] else got[0]
            assert refused is None and not saved_rules.user_rules_file().exists(), (by, way)
            assert state.approved_keys and "no rule was saved" in capsys.readouterr().err, (by, way)
            state.approved_keys.clear()
            with asking(lambda *_, said=said: said):
                allowed = permit(_site("a.com", person_only=True)) is None
            # What's the person's alone isn't a session's to allow, and who an unknown one came from can't be said
            assert allowed is (by == UNKNOWN), by
            state.approved_keys.clear()
            capsys.readouterr()


@pytest.mark.parametrize("more", [{"secrets": ".env"}, {"person_decides": True}], ids=["secrets", "person_decides"])
def test_the_policy_classifier_isnt_asked_what_only_the_person_decides(repo, monkeypatch, classifier, more):
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", "classifier")
    model = classifier(says("allow"))
    with unattended():
        assert permit(Action("command", "Run it?", command="make x", **more))
    assert model.asked == []


def test_what_is_asked_together_shows_that_theres_more(repo):
    several = permissions._batch_item(Action("command", "Run it?", command="make x\nmake y"))
    assert several and "make x (+1 more lines)" in several.line
    settings = settings_action(repo / "modulus.toml", "a", "b")
    assert permissions._batch_item(settings) is None    # its change has to be seen whole


def test_what_you_always_allow_is_said_but_not_of_a_destructive_action(repo):
    write_log([decision(session=f"s{n}", workspace=str(repo)) for n in range(4)])
    assert "allowed this 4 times" in rule_commands.hint(Action("command", "Run it?", keys=("make x",)))
    assert rule_commands.hint(Action("command", "Run it?", keys=("make x",), destructive="deletes files")) == ""


def test_the_classifier_is_told_what_is_destroyed_and_may_answer_in_a_fence(repo, classifier):
    model = classifier(f"```json\n{says('allow')}\n```")
    with asking(never_asked):
        assert permit(Action("command", "Run it?", command="kill 123", destructive="stops running programs")) is None
    assert model.asked[0]["action"]["destructive"] == "stops running programs"


def test_what_the_classifier_costs_counts_for_the_agent(repo, monkeypatch, classifier):
    model, paid = classifier(says("allow")), []
    monkeypatch.setattr(Agent, "_record_call_cost", lambda self, llm, response: paid.append(llm))
    agent_with_shell(tool_call("run_command", command="touch made.txt"), "done").message("make it")
    assert model in paid


def test_a_coordinator_sees_a_script_its_own_files_dont_have(repo, tmp_path, monkeypatch):
    script = tmp_path / "x.sh"
    script.write_text("echo hello\n")
    for elsewhere in (True, False):
        monkeypatch.setattr(shell, "_reports_to_another", lambda: elsewhere)
        details = shell.command_action(f"bash {script}").details or {}
        assert [found["text"] for found in details.get("scripts", [])] == (["echo hello\n"] if elsewhere else [])


def test_the_sandbox_doesnt_contain_publishing(repo, monkeypatch):
    monkeypatch.setattr(shell, "sandbox_network", lambda: False)
    assert shell._sandbox_contains("npm run build") and not shell._sandbox_contains("npm publish")


def test_a_plan_that_waits_for_a_yes_holds_back_a_write_outside(repo, tmp_path, monkeypatch):
    monkeypatch.setitem(state.plans, state.workspace(), "pending")
    with asking(never_asked), pytest.raises(ValueError, match="this is a @plan request"):
        permissions.reach(str(tmp_path / "a.txt"), "write")


def test_a_deny_rule_for_python_comes_before_the_question_about_secrets(repo):
    write_rules('deny = ["*python* -c *"]\n')
    with asking(never_asked), refused("forbids this command"):
        code("run_python")("print(open('.env').read())")
