# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Ask rules (`ask` in permissions.toml): what one names is the person's to decide each time, whatever else allows it."""
import json
import os
from contextlib import nullcontext

import pytest
from code_tools import state
from code_tools.approvals import permissions, saved_rules
from code_tools.checks import running_tests
from code_tools.coordination import rex, sending

from modulus.core import settings
from modulus.core.approvals.scope import Scope, with_scope
from modulus.core.git.flow_worktree import _READ_ONLY_CHECKOUT
from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.human import PERSON, Answer, asking, question_info, unattended
from modulus.core.resources.inbox import TaskInbox, with_inbox
from modulus.core.sessions import bus
from tests.support.approvals import Person, all_decisions, decisions, mode, never_asked, says, write_rules
from tests.support.tool_parts import code, shell

DEPLOY = "python3 scripts/guarded.py --live"


@pytest.fixture
def ran(repo, monkeypatch):
    """The commands that would have run."""
    commands = []
    monkeypatch.setattr(shell, "run_process", lambda command, *_, **__: commands.append(command) or (0, ""))
    monkeypatch.setattr(shell, "_start_background", lambda command, *_, **__: commands.append(command) or "p1")
    return commands


def asks_once(do, *answers, rule):
    """`do` puts one question to the person, who says no unless told otherwise: yes or no, and marked as theirs."""
    with asking(person := Person(*answers or ("no",))), nullcontext() if answers else pytest.raises(ValueError, match="declined"):
        do()
    assert [choices for _, choices in person.asked] == [["yes", "no"]] and person.only_theirs == [True], person.asked
    assert f"ask = '{rule}'" in person.asked[0][0], person.asked


@pytest.mark.parametrize("value, rules, command, rule", [
    ("ask", 'allow = ["git push"]', "git push origin main", "git push"),           # an allow rule
    ("ask", 'allow = ["*"]', "ls && git push", "git push"),                        # one part of several
    ("auto", "", DEPLOY, "scripts/guarded.py"),                                   # a guarded run the classifier allows
    ("auto", "", f"cd . && timeout 5 env A=1 {DEPLOY}", "python scripts/guarded.py"),
    ("auto", "", "bash -c 'git -C . push'", "git push"),
    ("auto", "", "echo x | xargs git push", "git push"),
    ("allow", "", "make release", "make release"),                                 # the mode
    ("allow", "", "git status", "git status"),                                     # the read-only shortcut
    ("auto", "", "git log | head", "git log"),
])
@pytest.mark.parametrize("more", [{}, {"background": True}])
def test_nothing_lets_through_a_command_an_ask_rule_names(ran, monkeypatch, classifier, value, rules, command, rule, more):
    mode(monkeypatch, value)
    write_rules(f"{rules}\nask = [{json.dumps(rule)}]\n")
    model = classifier(says("allow"))
    state.approved_keys.update({"git push", "make release"})    # a yes for the session
    asks_once(lambda: shell.run_command(command, **more), rule=rule)
    assert not ran and not model.asked


def test_a_rule_for_a_script_names_it_however_it_is_started(repo, ran, monkeypatch):
    mode(monkeypatch, "allow")
    write_rules('ask = ["scripts/deploy.sh"]\n')
    asked = []
    for start in ("", "./", f"{repo}/", "bash ", "sh -x ./", "bash -o pipefail ", "source ", ". ", "sudo ./", "uv run --no-sync ",
                  "uv run --with x python -u ", "cat ", "git add "):
        with asking(person := Person("no")), nullcontext() if start in ("cat ", "git add ") else pytest.raises(ValueError):
            shell.run_command(f"{start}scripts/deploy.sh --live")
        asked += [start] if person.asked else []
    for command in ("bash -c './scripts/deploy.sh'", "bash <<'EOF'\nscripts/deploy.sh\nEOF", "cat <<EOF | sh\nscripts/deploy.sh\nEOF"):
        asks_once(lambda command=command: shell.run_command(command), rule="scripts/deploy.sh")
    assert len(asked) == 11 and ran == ["cat scripts/deploy.sh --live", "git add scripts/deploy.sh --live"], (asked, ran)


def test_a_rule_about_messages_counts_for_the_sessions_own_workers(repo, monkeypatch):
    write_rules('ask = ["message: session wwww"]\n')
    monkeypatch.setattr(sending, "find_session", lambda query: ({"session_id": query, "rex_block": "block:1"}, ""))
    monkeypatch.setattr(sending, "is_own_worker", lambda _: True)
    monkeypatch.setattr(sending, "_send_request", lambda target, *_: f"sent to {target['session_id']}")
    with asking(person := Person("no", "yes")):
        said = [sending.send_to_session(to, "Go on") for to in ("wwww", "wwww", "vvvv")]
    assert "declined" in said[0] and said[1:] == ["sent to wwww", "sent to vvvv"] and person.only_theirs == [True] * 2


def test_a_yes_to_an_ask_rule_counts_once_and_is_never_remembered(ran, monkeypatch):
    write_rules('ask = ["make release"]\n')
    before = saved_rules.user_rules_file().read_text()
    for answer in ("yes", "yes, for this session", "yes, always in every project"):
        ran.clear()
        # The longer ones aren't offered: typed anyway, they're a yes to this once
        asks_once(lambda: shell.run_command("make release"), answer, rule="make release")
        assert ran == ["make release"] and not state.approved_keys, answer
    assert saved_rules.user_rules_file().read_text() == before


def test_the_sandbox_a_read_only_checkout_and_the_test_tool_ask_too(repo, ran, monkeypatch):
    write_rules('ask = ["touch", "git log", "python -m pytest"]\n')
    monkeypatch.setattr("code_tools.shell.approval.sandbox_on", lambda: True)
    asks_once(lambda: shell.run_command("touch a"), rule="touch")
    token = _READ_ONLY_CHECKOUT.set(True)
    try:
        asks_once(lambda: shell.run_command("git log"), rule="git log")
    finally:
        _READ_ONLY_CHECKOUT.reset(token)
    monkeypatch.setattr(running_tests, "run_process", lambda *_, **__: pytest.fail("ran the tests"))
    state.baselines[repo.resolve()] = {"snapshot": "HEAD"}
    for call in ({"paths": ["tests/test_calc.py"]}, {"paths": ["tests/test_calc.py"], "before_change": True}, {}):
        asks_once(lambda call=call: running_tests.run_tests(**call), rule="python -m pytest")


def test_folder_rules_ask_wherever_the_folder_is_open(repo, tmp_path, monkeypatch, outside):
    """Inside the workspace, in an added folder, under @scope, in a worktree of the repository, and in a search around it."""
    notes = repo / "private"
    notes.mkdir()
    (notes / "a.txt").write_text("secret plan\n")
    (notes / "kept.py").write_text("def hidden_plan():\n    return 1\n\nhidden_plan()\n")
    write_rules(f'allow = ["read: {outside.parent}"]\nask = ["read: {notes}", "read: {outside.parent}", "write: {repo}/src"]\n')
    asks_once(lambda: code("read_file")("private/a.txt"), rule=f"read: {notes}")
    asks_once(lambda: code("search")("plan"), rule=f"read: {notes}")
    asks_once(lambda: code("definition")("hidden_plan"), rule=f"read: {notes}")
    (repo / "uses.py").write_text("from private.kept import hidden_plan\n\nhidden_plan()\n")
    with asking(never_asked):
        used = code("references")("hidden_plan")
    assert "uses.py:3" in used and "private/kept.py not shown" in used and "private/kept.py:4" not in used
    asks_once(lambda: code("write_file")("src/new.py", "x = 1\n"), rule=f"write: {repo}/src")
    settings.set_var("CODE_ADDED_DIRS", str(outside.parent))
    with with_scope(Scope(folders=(outside.parent,))):
        asks_once(lambda: code("read_file")(str(outside)), rule=f"read: {outside.parent}")
    with asking(never_asked):
        code("read_file")("pkg/calc.py")
    worktree = tmp_path / "worktree"
    (worktree / "private").mkdir(parents=True)
    (worktree / "private/a.txt").write_text("secret plan\n")
    tokens = ORIGIN_WORKSPACE.set(str(repo)), WORKSPACE_OVERRIDE.set(str(worktree))
    try:
        asks_once(lambda: code("read_file")("private/a.txt"), rule=f"read: {notes}")
    finally:
        ORIGIN_WORKSPACE.reset(tokens[0])
        WORKSPACE_OVERRIDE.reset(tokens[1])


def test_a_command_typed_into_a_pane_asks_however_it_gets_there(repo, panes, monkeypatch, classifier):
    mode(monkeypatch, "auto")
    classifier(says("allow"))
    write_rules('ask = ["npm publish", "web: example.com"]\nallow = ["rex:open", "npm *"]\n')
    rex.rex_panes.add("block:1")
    monkeypatch.setattr(rex, "_ours", lambda *_: True)
    monkeypatch.setattr(rex, "_pane_id", lambda target, *_: target)
    monkeypatch.setattr(rex, "_shows_connect", lambda *_: None)

    def sent():
        return [args for args in panes if args[1] in ("send", "send-key", "split", "new-tab")]
    asks_once(lambda: rex.open_terminal("npm publish"), rule="npm publish")
    asks_once(lambda: rex.send_terminal("block:1", "npm publish"), rule="npm publish")
    assert not sent()
    # In two parts, and a line of the shell's history that Up brings back
    rex.send_terminal("block:1", "npm pub", enter=False)
    asks_once(lambda: rex.send_terminal("block:1", "lish"), rule="npm publish")
    monkeypatch.setattr(rex, "_typed", {})
    monkeypatch.setattr(rex, "run_program", lambda args, timeout=30: panes.append(args) or (0, "done\n~/x $ npm publish\n"))
    rex.send_terminal("block:1", key="up")
    asks_once(lambda: rex.send_terminal("block:1", key="enter"), rule="npm publish")
    assert [args[-1] for args in sent()] == ["npm pub", "up"]


def test_a_deny_wins_over_an_ask_rule_and_sees_through_the_same_wrappers(ran, monkeypatch):
    mode(monkeypatch, "allow")
    write_rules('deny = ["git push"]\nask = ["git push", "git *"]\nallow = ["*"]\n')
    got_through = []
    for command in ("git push", "git -C . push", "env A=1 git push", "bash -c 'git push'", "nohup git push", "timeout 5 git push",
                    "sudo git push", "eval 'git push'", "echo x | xargs git push", "bash <<< 'git push'", "! git push"):
        with asking(never_asked):
            try:
                shell.run_command(command)
                got_through.append(command)
            except ValueError as e:
                got_through += [] if "forbids" in str(e) else [f"{command}: {e}"]
    assert not got_through and not ran


def test_with_no_one_to_ask_it_is_declined_naming_the_rule(ran, monkeypatch):
    mode(monkeypatch, "allow")
    write_rules('ask = ["make release", "web:example.com"]\nallow = ["make release", "web:*"]\n')
    with pytest.raises(ValueError, match=r"ask = 'make release'.*no one can answer here.*Only a person's yes"):
        shell.run_command("make release")
    assert not ran and decisions()[-1]["outcome"] == "declined"
    site, other = (permissions.Action("network", "Read a page?", keys=(f"web:{name}",)) for name in ("example.com", "other.org"))
    assert "web:example.com" in (permissions.permit(site) or "") and permissions.permit(other) is None


@pytest.mark.parametrize("worker", [False, True])
def test_the_question_waits_and_its_yes_counts_once(repo, monkeypatch, worker):
    """In an automatic turn of a chat, and in any turn of a worker, whose person may be elsewhere."""
    mode(monkeypatch, "allow")
    write_rules('ask = ["make release"]\n')
    got = []
    box = TaskInbox(got.append)
    monkeypatch.setattr(bus, "coordinator_of", lambda *_: bus.Coordinator("boss", live=True) if worker else None)
    with with_inbox(box), asking(never_asked) if worker else unattended():
        for _ in range(2):    # trying it again leaves no second question
            assert "waiting" in (shell._approve("make release") or "")
        [kept] = box.kept_questions()
        assert kept.choices == ["yes", "no"] and kept.info["person_only"] and "ask = 'make release'" in kept.question
        assert shell._approve("make test") is None    # other work goes on
        box.answer_question(kept.id, Answer("yes", PERSON))
        assert "allowed this: make release" in got[0]
        assert "waiting" in (shell._approve("make release now") or "")    # not another command
        write_rules('ask = ["make release"]\ndeny = ["make release"]\n')
        assert "forbids" in (shell._approve("make release") or "")    # a deny added since wins
        write_rules('ask = ["make release"]\n')
        assert shell._approve("make release") is None
        assert "waiting" in (shell._approve("make release") or "")


def test_a_rules_file_that_cant_be_read_never_switches_rules_off_silently(ran, monkeypatch, capsys):
    mode(monkeypatch, "allow")
    file = saved_rules.user_rules_file()
    for broken in ('ask = ["make release"\n', 'ask = "make release"\n', 'deny = [1]\n'):
        # Never read by this process: any rule could be in it, so what needs approval is asked about
        monkeypatch.setattr(saved_rules, "_last_read", {}, raising=False)
        write_rules(broken)
        with asking(person := Person("no")), pytest.raises(ValueError, match="declined"):
            shell.run_command("make anything")
        assert str(file) in person.asked[0][0] and "modulus verify" in person.asked[0][0], broken
        # Read before: what it had then still counts
        write_rules('deny = ["git push"]\nask = ["make release"]\n')
        assert saved_rules.ask_rules() == ["make release"]
        write_rules(broken)
        with asking(never_asked), pytest.raises(ValueError, match="forbids"):
            shell.run_command("git push")
        asks_once(lambda: shell.run_command("make release"), rule="make release")
        shell.run_command("make other")
        assert ran.pop() == "make other" and "the rules it had still count" in capsys.readouterr().err
    file.unlink()
    with asking(never_asked):
        shell.run_command("make release")


def test_what_no_ask_rule_names_is_decided_as_before(ran, monkeypatch, classifier):
    """The same actions with and without ask rules about other things: the same questions, answers and log."""
    def decide():
        seen = []
        for value in ("ask", "auto", "allow"):
            mode(monkeypatch, value)
            model = classifier(says("allow"))
            for command in ("git status", "touch a", "make x", "git push", "rm -rf ~/other", "git reset --hard", "cat .env"):
                state.approved_keys.clear()
                with asking(person := Person("no")):
                    try:
                        shell.run_command(command)
                    except ValueError as e:
                        seen.append(str(e))
                seen.append((value, command, person.asked, len(model.asked)))
        logged = [{k: v for k, v in line.items() if k not in ("at", "id")} for line in all_decisions()]
        return seen, logged, list(ran)
    write_rules('allow = ["make"]\ndeny = ["git push"]\n')
    before = decide()
    for log in (saved_rules.user_rules_file().parent / ".modulus").rglob("*.jsonl"):
        log.unlink()
    ran.clear()
    write_rules(f'allow = ["make"]\ndeny = ["git push"]\nask = ["docker", "git pull", "read: {os.sep}nowhere"]\n')
    assert decide() == before


def test_a_rule_from_the_chat_shows_what_it_catches_and_is_saved_by_the_persons_yes_alone(repo, monkeypatch):
    propose, lines = code("propose_ask_rule"), ["git -C . push", "cd x && git push", "./release.sh"]
    with asking(never_asked), pytest.raises(ValueError, match="guidance only"):
        propose("before anything risky", lines)
    for answer, by in (("no", PERSON), ("only on main", PERSON), ("yes, in every project", "session:boss"), ("yes, in every project", "unknown")):
        with asking(lambda *_, answer=answer, by=by: Answer(answer, by)):
            assert "Nothing was saved" in propose("git push", lines), (answer, by)
    assert not saved_rules.user_rules_file().exists()
    seen = []
    with asking(lambda question, choices: seen.append((question, choices, question_info())) or Answer("yes, in this workspace", PERSON)):
        assert "./release.sh" in propose("git  push", lines)
        propose("read: private")
    (shown, choices, info), (folder, _, _) = seen
    catches, misses = shown.split("It doesn't ask about:")
    assert all(line in catches for line in lines[:2]) and "./release.sh" in misses and "inside a script" in misses
    assert choices == ["yes, in this workspace", "yes, in every project", "no"] and info["person_only"] and "file tools" in folder
    assert saved_rules.ask_rules() == ["git push", f"read: {repo.resolve()}/private"] and saved_rules.all_rules() == ([], [])
    with asking(never_asked):
        assert "already" in propose("git push", lines)
    monkeypatch.setenv("CODE_WORKSPACE", str(repo.parent))    # it was for that workspace
    assert saved_rules.ask_rules() == []


def test_permissions_lists_ask_rules_and_says_which_sentences_arent_enforced(approvals_chat):
    write_rules('ask = ["git push"]\n[auto]\nask = ["before anything is published"]\n')
    said = approvals_chat("/permissions")
    enforced, guidance = said.split("Guidance only")
    assert "each time" in enforced and "git push" in enforced and "before anything is published" not in enforced
    assert "nothing enforces" in guidance and "before anything is published" in guidance
    write_rules("ask = [")
    saved_rules._last_read.clear()
    assert "can't be read" in approvals_chat("/permissions")

