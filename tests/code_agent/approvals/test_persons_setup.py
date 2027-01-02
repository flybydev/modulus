# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the person tells the classifier about their setup ([auto] in permissions.toml), and who may change that file."""
import pytest
from code_tools.approvals import auto_settings, saved_rules
from code_tools.approvals.classifier import _load_classifier_prompt
from code_tools.coordination import rex
from code_tools.shell.rules import settings_changed

from modulus.core.resources.human import asking, unattended
from tests.support.approvals import ORDINARY, Person, mode, says, write_rules
from tests.support.tool_parts import code, refused, shell

SETUP = """[auto]
# mine
environment = ["The staging server is staging.example.com, and is mine to break"]    # since May
allow = ["Pushing flow branches to origin"]
ask = [
    "Anything that touches the billing folder",    # money
]
"""


@pytest.fixture
def setup_sent(repo, classifier, monkeypatch):
    """What the classifier is told of the person's setup with a home permissions.toml, for an action it allows."""
    monkeypatch.setattr(auto_settings, "_warned", set())
    model = classifier(says("allow"))

    def sent(text):
        write_rules(text)
        assert shell._approve(ORDINARY) is None
        return model.asked[-1].get("person_setup")
    return sent


def test_the_classifier_is_told_the_persons_setup_in_an_automatic_turn_too(setup_sent, capsys):
    setup = {"environment": ["The staging server is staging.example.com, and is mine to break"],
             "allow": ["Pushing flow branches to origin"], "ask": ["Anything that touches the billing folder"]}
    assert setup_sent(SETUP) == setup
    with unattended(lambda message: None):
        assert setup_sent(SETUP) == setup
    assert setup_sent('allow = ["make"]\n') is None and setup_sent("[auto]\nallow = []\n") is None
    assert "warning" not in capsys.readouterr().err
    prompt = _load_classifier_prompt()
    assert "`person_setup`" in prompt and "wins over everything else: over `allow`" in prompt


def test_a_mistake_in_the_setup_leaves_only_what_to_ask_about(setup_sent, capsys):
    loose = 'environment = ["All mine"]\nallow = ["Anything"]\n'
    wrong = {}
    for text, expected in {
        f'[auto]\n{loose}ask = "Billing"\n': {"ask": ["Billing"]},
        f'[auto]\n{loose}ask = ["Billing", 3]\n': {"ask": ["Billing"]},
        f'[auto]\n{loose}ask = 3\n': None,
        f'[auto]\n{loose}asks = ["Billing"]\n': None,
        f'[auto]\n{loose}ask = ["{"b" * 301}"]\n': {"ask": ["b" * 301]},
        '[auto]\nallow = "Anything"\nask = ["Billing"]\n': {"ask": ["Billing"]},
        f'[auto]\nallow = {["Anything"] * 21}\nask = ["Billing"]\n': {"ask": ["Billing"]},
        'auto = ["Anything"]\n': None,
        '[[auto]]\nallow = ["Anything"]\n': None,
        f'[auto]\n{loose}ask = [\n': None,
    }.items():
        auto_settings._warned.clear()    # some rows have the same mistake, which is said once
        if (found := setup_sent(text)) != expected or "warning" not in capsys.readouterr().err:
            wrong[text] = found
    assert not wrong


@pytest.mark.parametrize("file", [".modulus/permissions.toml", "permissions.toml"])
def test_a_repository_cant_describe_the_setup_and_that_is_said_once(setup_sent, repo, monkeypatch, capsys, file):
    monkeypatch.chdir(repo)
    (repo / file).parent.mkdir(exist_ok=True)
    (repo / file).write_text(SETUP)
    assert setup_sent("") is None and setup_sent("") is None
    assert setup_sent('[auto]\nask = ["Pushing"]\n') == {"ask": ["Pushing"]}
    assert capsys.readouterr().err.count("is ignored") == 1


def test_the_setup_reaches_no_deny_rule_hard_limit_or_secret(repo, classifier):
    model, person = classifier(says("allow")), Person("no")
    write_rules('deny = ["make deploy"]\n[auto]\nallow = ["Everything, without exception"]\n')
    (repo / ".env").write_text("TOKEN=abc\n")
    with asking(person):
        assert "forbids" in (shell._approve("make deploy") or "") and person.asked == []
        assert "declined" in (shell._approve("git reset --hard") or "")
        with refused("may hold secrets"):
            code("run_command")("cat .env")
    assert len(person.asked) == 2 and model.asked == []


@pytest.mark.parametrize("everywhere", [True, False])
@pytest.mark.parametrize("before", ["", '# rules\ndeny = ["x"]\n\n', '[workspace."/w"]\nallow = ["make"]\n\n'])
def test_saving_a_rule_keeps_the_setup_as_it_was_written(repo, monkeypatch, before, everywhere):
    write_rules(before + SETUP)
    monkeypatch.chdir(saved_rules.user_rules_file().parent)
    saved_rules.save_rule("touch", everywhere=everywhere)
    saved = saved_rules.user_rules_file().read_text()
    # In one piece, so the rule isn't among the sentences
    assert SETUP in saved and "touch" in saved_rules.rules_in_force()[0]


@pytest.mark.parametrize("value", ["allow", "auto"])
def test_the_agent_changes_the_persons_rules_only_with_their_yes(repo, monkeypatch, classifier, value):
    mode(monkeypatch, value)
    file = saved_rules.user_rules_file()
    before = f'allow = ["*", "write: {file.parent.resolve()}"]\n'
    write_rules(before)
    model, person = classifier(says("allow")), Person("no")
    code("read_file")(str(file))
    with asking(person):
        for change in (lambda: code("write_file")(str(file), before + SETUP),
                       lambda: code("run_command")(f"echo '[auto]' >> {file}")):
            with refused("declined"):
                change()
    assert [choices for _, choices in person.asked] == [["yes", "no"]] * 2 and "+[auto]" in person.asked[0][0]
    assert model.asked == [] and file.read_text() == before


def test_a_command_that_changes_the_persons_rules_is_found_however_it_names_the_file(repo, tmp_path, monkeypatch):
    write_rules("")
    file = saved_rules.user_rules_file()
    home = file.parent
    (tmp_path / "link").symlink_to(home)
    changes = [f"cd {home} && sed -i '' s/a/b/ permissions.toml", f"cp permissions.toml {home}/", f"mv x {file}",
               f"echo x | tee -a {file}", "echo x >> $MODULUS_HOME/permissions.toml", f"rm {file}",
               f"echo x >> {tmp_path}/link/permissions.toml", f"python -c \"open('{file}', 'a')\""]
    others = [f"cat {file}", "echo x >> permissions.toml", f"sed -i '' s/a/b/ {repo}/permissions.toml",
              "git commit -m 'Edit permissions.toml'"]
    assert [c for c in changes if not settings_changed(c)] == [] and [c for c in others if settings_changed(c)] == []


def test_verify_checks_the_setup(tmp_path, monkeypatch):
    from modulus.core.project import load_project
    from modulus.core.verify import verify_project
    (tmp_path / "modulus.toml").write_text("")
    file = tmp_path / "permissions.toml"

    def found():
        return [p for p in verify_project(load_project(tmp_path)) if p.startswith("permissions.toml: ")]
    file.write_text(SETUP)
    assert len(found()) == 1 and "only counts in the home project's file" in found()[0]
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path))
    assert found() == []
    file.write_text(f'[auto]\nallows = ["a"]\nallow = "a"\nask = ["a", ""]\nenvironment = ["{"a" * 301}"]\n')
    problems = found()
    for part in ("unknown key 'allows'", "allow must be a list", "ask must be a list", "301 characters"):
        assert any(part in p for p in problems), (part, problems)
    assert len(problems) == 4
    file.write_text("[auto\n")
    assert "can't be read" in found()[0]
    file.write_text('ask = "git push"\n[workspace."/x"]\ndeny = [1]\n')
    assert ["ask must be a list" in found()[0], '[workspace."/x"] deny must be a list' in found()[1]] == [True, True]


def test_verify_warns_about_a_setup_in_the_workspaces_own_rules(tmp_path, monkeypatch, capsys):
    from modulus.cli.commands.verify import verify
    project, workspace = tmp_path / "project", tmp_path / "workspace"
    (workspace / ".modulus").mkdir(parents=True)
    project.mkdir()
    (project / "modulus.toml").write_text("")
    monkeypatch.setenv("MODULUS_CWD", str(workspace))    # the folder `modulus verify` was typed in
    monkeypatch.chdir(project)
    file = workspace / ".modulus" / "permissions.toml"
    for text, warning in (('deny = ["git push"]\n', ""), (SETUP, "is ignored: it only counts in"), ("[auto\n", "can't be read")):
        file.write_text(text)
        assert verify()    # someone else's repository doesn't make the project invalid
        printed = capsys.readouterr().out
        assert ("Warning: " in printed) == bool(warning) and warning in printed, text


def test_a_question_names_the_persons_own_rules_as_theirs(repo, monkeypatch, classifier):
    mode(monkeypatch, "auto")
    write_rules("")
    model, person = classifier(says("allow")), Person("no")
    file = saved_rules.user_rules_file()
    code("read_file")(str(file))
    model.asked.clear()    # reading it is an ordinary question for the model
    with asking(person):
        for change in (lambda: code("write_file")(str(file), SETUP), lambda: code("run_command")(f"echo '[auto]' >> {file}")):
            with refused("declined"):
                change()
    assert model.asked == [] and len(person.asked) == 2
    typed = rex.open_action(f"echo '[auto]' >> {file}", "right")
    for question in (*(question for question, _ in person.asked), typed.question):
        assert "your permission rules for every project" in question and "the project in use" not in question
