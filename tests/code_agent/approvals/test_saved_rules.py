# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a saved rule may settle: a broad one nothing in auto mode, and none a delete outside the workspace that it doesn't
name. Every command here is only judged: what would run it is replaced.
"""

import json
import os
import tempfile
from pathlib import Path

import pytest

from modulus.core.approvals import allow_rules
from modulus.core.insights import Report, decision_logs, load_decisions
from modulus.core.project import home
from modulus.core.resources.human import asking, unattended
from modulus.core.sessions.bus import with_session_context
from tests.code_agent.approvals.test_permissions import Person, classifier, code, mode, rules, says  # noqa: F401
from tests.core.approvals.test_approvals import chat  # noqa: F401  (a fixture)
from tests.support.tool_parts import deleted_outside, shell

from code_tools.approvals import decision_log, delete_targets, permissions  # noqa: E402  # isort: skip
from code_tools.coordination import rex  # noqa: E402  # isort: skip

OUTSIDE = "~/Documents/other"


@pytest.fixture
def ran(repo, monkeypatch):
    """The commands that would have run, in the workspace or in a Rex pane."""
    commands = []

    def run(command, *args, **kwargs):
        commands.append(command)
        return 0, ""

    def run_rex(args, **kwargs):
        if args[1] in ("send", "split", "new-tab", "run"):
            commands.append(args[-1])
        return 0, "block:new-1\n"
    monkeypatch.setattr(shell, "run_process", run)
    monkeypatch.setattr(rex, "_run", run_rex)
    monkeypatch.setattr(rex, "_rex_available", lambda: "/usr/bin/rex")
    monkeypatch.setattr(rex, "_shows_connect", lambda *_: None)
    monkeypatch.setattr(rex, "_ours", lambda *_: True)
    monkeypatch.setattr(rex, "_pane_id", lambda target, *_: target)
    monkeypatch.setattr(rex, "_pane_name", lambda target, *_: target)
    return commands


def log():
    """The decisions, and what a rule or the mode let through, in the order they were logged."""
    return sorted((line for file in decision_logs(home()) for line in load_decisions(file)), key=lambda line: line["at"])


def run(command):
    return shell.run_command(command)


def type_it(command):
    return rex.send_terminal("block:new-1", command)


def in_new_pane(command):
    return permissions.permit(rex.open_action(command, "right"))


# --- Which rules are broad ---

def test_a_rule_is_broad_when_it_doesnt_say_what_it_runs_or_changes():
    wide = """python3 | python3 * | python3.12 | python3 -c | python3 - | /usr/bin/python3 | node | bash | bash * | sh -c | perl -e
        xargs | env | env FOO=1 | timeout | timeout 60 | sudo | sudo python3 | env python3 * | nohup bash | time * | command *
        uv run | uv run * | uv run python3 | npx | npx * | npm run | npm run * | make | make * | make -j4 | yarn run | go run
        rm | rm * | rm -rf | rm -rf * | mv | cp * | sed | sed -i | sed -i s/a/b/ | chmod | chmod +x | chmod -R 777 * | find
        git | git * | git -C /x | rex | rex * | modulus | modulus * | docker run | * | *sh | * install | py* | ssh | ssh *
        ssh box: python3 | FOO=1 python3 | */check.sh | CI=* | CI=* pytest
        caffeinate | caffeinate python3 | caffeinate -t 60 bash | busybox | busybox sh | parallel | parallel -j 4 python3 | parallel :::
        watch | watch -n 2 python3 | ionice -c 3 node | chronic | flock /tmp/x | flock /tmp/x python3 | strace -o out python3""".replace("\n", " | ").split(" | ")
    narrow = """git push | git push * | git push --force origin main | python3 scripts/build.py | python3 scripts/build.py *
        python3 -m pytest | npm run test | npm run test* | npm install | npm run make | make test | make -j4 test | check.sh
        ./check.sh | bash scripts/test.sh | uv run pytest | npx eslint | timeout 60 pytest | sudo systemctl restart x
        rm -rf build | rm -rf ~/scratch/* | mv a.txt b.txt | sed -i s/a/b/ x.py | chmod +x run.sh | touch | cargo build
        docker compose up | modulus verify | ssh box | ssh box: git pull | read:~/notes | web:* | rex:open | pytest *
        node server.js | caffeinate make test | caffeinate -t 60 make test | watch -n 2 git status | flock /tmp/x make test""".replace("\n", " | ").split(" | ")
    wrong = [rule.strip() for rule in wide if rule.strip() and not allow_rules.broad(rule.strip())]
    wrong += [f"{rule.strip()}: {why}" for rule in narrow if rule.strip() and (
        why := allow_rules.broad(rule.strip()))]
    assert not wrong


# --- Broad rules in auto mode ---

@pytest.mark.parametrize("go", [run, type_it, in_new_pane])
def test_auto_mode_leaves_what_only_a_broad_rule_covers_to_the_model(ran, monkeypatch, classifier, go):  # noqa: F811
    mode(monkeypatch, "auto")
    rules('allow = ["python3", "rm", "rex:open", "git push"]\n')
    for command in ("python3 /tmp/x.py", "ls && python3 /tmp/x.py", f"rm -rf {OUTSIDE}"):
        model = classifier(says("allow"))
        with asking(Person("no")):
            go(command)
        assert len(model.asked) == 1, command
        assert log()[-1]["classifier"]["answer"] == "allow" and "by" not in log()[-1]
    # A narrow rule settles it without a question or the model
    model = classifier(says("ask"))
    with asking(Person("no")):
        go("git push")
    assert not model.asked and log()[-1]["by"] == "rule" and "git push" in log()[-1]["rules"]


def test_a_broad_rule_settles_nothing_in_an_automatic_turn_either(ran, monkeypatch, classifier):  # noqa: F811
    mode(monkeypatch, "auto")
    rules('allow = ["rm", "python3 *"]\n')
    for command in (f"rm -rf {OUTSIDE}", "python3 /tmp/x.py"):
        model = classifier(says("ask"))
        with unattended(), pytest.raises(ValueError):
            run(command)
        assert model.asked, command
    assert not ran


def test_outside_auto_mode_broad_rules_count_and_deny_rules_always_do(ran, monkeypatch, classifier):  # noqa: F811
    model = classifier(says("allow"))
    rules('allow = ["python3"]\ndeny = ["make"]\n')
    for value in ("ask", "allow"):
        mode(monkeypatch, value)
        with asking(Person("no")):
            run("python3 x.py")
        assert log()[-1]["rules"] == ["python3"]
    mode(monkeypatch, "auto")
    with pytest.raises(ValueError, match="forbids"):
        run("make x")
    assert not model.asked and len(ran) == 2


def test_an_answer_for_the_session_counts_in_auto_mode(ran, monkeypatch, classifier):  # noqa: F811
    mode(monkeypatch, "auto")
    model = classifier(says("ask"))
    person = Person("yes, for this session")
    with asking(person):
        run("python3 x.py")
        run("python3 x.py --again")
    assert len(person.asked) == 1 and len(model.asked) == 1 and len(ran) == 2
    assert not any(line.get("by") for line in log())


def test_a_broad_key_is_never_offered_or_saved_as_a_rule(ran, monkeypatch):
    mode(monkeypatch, "ask")
    person = Person("yes, always")    # typed: it isn't offered
    with asking(person):
        run("npx")
        in_new_pane("npm run")
    assert person.asked and not any("always" in choice for _, choices in person.asked for choice in choices)
    assert not permissions._user_file().exists()


def test_a_rule_set_aside_is_said_once_in_a_session_and_listed(ran, monkeypatch, classifier, chat):  # noqa: F811
    from modulus.core.resources import agent
    said = []
    monkeypatch.setattr(agent, "report_progress", said.append)
    mode(monkeypatch, "auto")
    classifier(says("allow"))
    text = 'allow = ["python3", "git push"]\n'
    rules(text)
    for session in ("one", "one", "two"):
        with with_session_context(session, 1, os.getcwd()):
            run("touch x")
            run("python3 x.py")
    assert len(said) == 2 and "`python3`" in said[0] and "/permissions" in said[0]
    listed = chat("/permissions")
    assert "python3: `python3` runs any code" in listed and "git push:" not in listed
    mode(monkeypatch, "ask")
    assert "runs any code" not in chat("/permissions")
    assert permissions._user_file().read_text() == text


# --- The log ---

def test_what_a_rule_or_the_mode_let_through_is_logged_and_counts_as_nobodys_decision(ran, monkeypatch):
    rules('allow = ["npm install", "touch"]\n')
    mode(monkeypatch, "allow")
    for _ in range(3):
        run("npm install left-pad && touch x")
        run("make x")
    run("git status")    # needs no approval, so there's nothing to log
    lines = log()
    assert [line.get("by") for line in lines] == ["rule", "mode"] * 3
    assert lines[0]["rules"] == ["npm install", "touch"] and "rules" not in lines[1]
    assert not allow_rules.suggestions([{**line, "person": "yes", "session": f"s{i}"} for i, line in enumerate(lines)])

    # In a file of its own, which has a limit: the person's decisions keep theirs, whatever a rule lets through
    assert not permissions.decisions_file().exists()
    monkeypatch.setattr(decision_log, "ALLOWED_LIMIT", 10)
    run("make x")
    assert len(log()) == 7 and decision_logs(home())[1].exists() and not decision_log.allowed_file().exists()

    counts = Report()
    counts.add_decisions(lines)
    assert (counts.approvals["decisions"], counts.approvals["rule_allowed"], counts.approvals["mode_allowed"]) == (0, 3, 3)
    assert "3 actions went ahead by a saved rule and 3 by the mode allow" in counts.approvals_summary()


def test_a_key_in_a_rule_isnt_logged(ran, monkeypatch):
    mode(monkeypatch, "ask")
    rules('allow = ["deploy --token abc123secret"]\n')
    run("deploy --token abc123secret")
    assert log()[-1]["by"] == "rule" and "abc123secret" not in json.dumps(log())


# --- Deletes outside ---

@pytest.fixture
def places(repo, monkeypatch, tmp_path):
    """A workspace that isn't in a temporary folder as far as the checks know, with links that lead outside."""
    # pytest's own folder is a temporary one (in /tmp on Linux), which would make everything beside the workspace fine to delete
    outside = tmp_path / "outside"
    (outside / "sub").mkdir(parents=True)
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp))
    monkeypatch.setattr(delete_targets, "_TEMPORARY", ())
    (repo / "link").symlink_to(outside)
    (repo / "build").mkdir()
    return outside, temp


@pytest.mark.parametrize("value", ["ask", "auto", "allow"])
def test_no_rule_covers_a_delete_outside_that_it_doesnt_name(places, monkeypatch, value):
    mode(monkeypatch, value)
    outside, temp = places
    rules('allow = ["rm -rf *", "rm -r build", "rm", "*", "find .", "find * -delete", "find", "cd", "xargs rm -f", "sh -c *", '
          '"git worktree remove", "shred x", "ln", "touch", "rsync", "caffeinate"]\n')
    commands = f"""
        rm -rf {outside}|rm -rf ../outside|cd .. && rm -rf outside|cd {outside} && rm -rf sub|rm -rf {OUTSIDE}|rm -rf ~/x
        rm -rf "$X"|rm -rf $(cat list)|rm -rf link/sub|rm -rf link/|rm -rf build ../outside|ls && rm -rf {outside}
        rm -rf build; rm -rf {outside}|find {outside} -delete|find .. -name x -delete|find .. -exec rm {{}} +|find -L . -delete
        ls | xargs rm -f|sh -c 'rm -rf {outside}'|git worktree remove ../outside|shred link/sub|rm -rf {temp}|rm -rf ~+/x
        cd - && rm -rf build|cd link/sub && rm -rf ../x|rm -rf {{a,/etc/x}}|echo $(rm -rf {outside})|unlink {outside}/x
        ln -s {outside} l; rm -rf l/x|rm -rf build/../../outside|(cd ..; rm -rf outside)|truncate -s 0 link/f
        d=$(mktemp -d); rm -rf $d/$X|env -C {outside} rm -rf sub|rmdir {outside}/sub|for i in 1 2; do cd ..; done; rm -rf build
        """.strip().replace("\n", "|").replace("ls | xargs", "ls  xargs").split("|")
    commands = [command.strip().replace("ls  xargs", "ls | xargs") for command in commands]
    commands += [f"bash <<'E'\nrm -rf {outside}\nE", f"bash -o pipefail <<'E'\nrm -rf {outside}\nE", *(text.format(outside) for text in (
        "find build -maxdepth 0 -exec rm -rf {} {{}} +", "find build -exec sh -c 'rm -rf {}' +", "find build -follow -type f -exec rm {{}} +",
        "find build -execdir rm -rf ../x +", "bash -c -- 'rm -rf {}'", "bash -c -e 'rm -rf {}'", "echo 'rm -rf {}' | bash -s now",
        "echo 'rm -rf {}' | bash /dev/stdin", "trap 'rm -rf {}' EXIT", "caffeinate rm -rf {}", "busybox rm -rf {}",
        "parallel rm -rf ::: {}", "uv run rm -rf {}", "git -C {} rm -rf src", "rm -rf l*/", "rm -rf */sub",
        "eval eval eval eval eval rm -rf {}", "rsync -a --delete build/ {}/", "rsync -a --del build/ {} --exclude x",
        "rsync -a build/ --delete-after ../outside", "rsync -a --delete build/ link", "rsync -a --delete build/ box:{}",
        "rsync -a --remove-source-files {}/ build/", "rsync -aK --delete build/ sub/", "rsync -e 'rm -rf {}' build/ box:x",
        "caffeinate rsync -a --delete build/ {}", "caffeinate find {} -delete"))]
    covered = [command for command in commands if shell.command_is_safe(command)]
    assert not covered


def test_deletes_inside_and_in_temporary_folders_are_covered_as_before(places, monkeypatch, tmp_path):
    mode(monkeypatch, "ask")
    monkeypatch.setenv("MODULUS_HOME", str(tmp_path / "home"))
    outside, temp = places
    rules('allow = ["rm *", "find *", "cd *", "git *", "npm *", "bash *", "rsync"]\n')
    with with_session_context("abc123", 1, os.getcwd()):
        folder = permissions.session_folder(create=True)
        wrong = [command for command in (
            "rm -rf build", "rm -f link", "cd build && rm -rf x", f"rm -rf {temp}/x", f"rm -f {folder}/notes.md",
            "find build -name x -delete", "find build -exec rm {} +", "git rm -r build", "git commit -m 'Drop the rm call'",
            f"rsync -a --delete {outside}/ build/", "rsync -a --exclude x --delete src/ build", f"rsync -a build/ {outside}/",
            f"rsync -a --delay-updates build/ {outside}/", "rsync -a --remove-source-files build/ box:x",
            "npm install x && rm -rf build", "bash -c 'rm -rf build'", "bash x.sh && rm -rf build", "d=$(mktemp -d) && rm -rf $d", "rm -rf ./build/*", "X=build; rm -rf $X")
            if not shell.command_is_safe(command)]
    assert not wrong


def test_deletes_in_tmp_are_covered_wherever_tmpdir_is(repo, monkeypatch, tmp_path):
    """Without `places`, which takes /tmp off the temporary folders."""
    mode(monkeypatch, "ask")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "temp"))
    rules('allow = ["rm *"]\n')
    assert shell.command_is_safe("rm -rf /tmp/some-x") and not shell.command_is_safe("rm -rf /tmp")


def test_a_rule_that_names_the_path_covers_the_delete(places, monkeypatch):
    outside, _ = places
    for value in ("ask", "auto"):
        mode(monkeypatch, value)
        rules(f'allow = ["rm -rf {outside}/sub", "rm -rf ~/scratch/*", "rm -rf ~/*"]\n')
        assert shell.command_is_safe(f"rm -rf {outside}/sub") and shell.command_is_safe("rm -rf ~/scratch/x")
        assert not shell.command_is_safe(f"rm -rf {outside}/sub {outside}") and not shell.command_is_safe("rm -rf ~/x")


def test_deletes_outside_go_to_the_person_and_from_a_pane_every_relative_one_does(places, ran, monkeypatch):
    mode(monkeypatch, "ask")
    outside, _ = places
    rules('allow = ["rm *", "rex:open"]\n')
    for go, command in ((run, f"rm -rf {outside}"), (type_it, f"rm -rf {outside}"), (type_it, "rm -rf build")):
        person = Person("no")
        with asking(person), pytest.raises(ValueError, match="declined"):
            go(command)
        assert len(person.asked) == 1
    with asking(person := Person("no")):
        assert in_new_pane(f"rm -rf {outside}") and in_new_pane("rm -rf build") is None
        run("rm -rf build")
    assert len(person.asked) == 1 and ran == ["rm -rf build"]


def test_no_rule_covers_a_delete_on_another_machine(repo, monkeypatch):
    mode(monkeypatch, "ask")
    rules('allow = ["ssh box", "ssh two: rm", "ssh two: make"]\n')
    covered = [command for command in ("ssh box make install", "ssh two make install", "ssh box rm -rf /srv/old",
                                       "ssh two rm -rf /srv/old") if shell.command_is_safe(command)]
    assert covered == ["ssh box make install", "ssh two make install"]


def test_the_paths_a_command_deletes_outside_are_found_for_other_checks(places):
    outside, _ = places
    found = deleted_outside(f"cd build; rm -rf x {outside}/sub; rm $Y")
    assert (f"{outside}/sub", Path(outside).resolve() / "sub") in [item[:2] for item in found]
    assert ("$Y", None) in [item[:2] for item in found] and len(found) == 2
