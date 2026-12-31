# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What mode "allow" covers of a command, by where its words say it writes (code_tools/approvals/classifier_facts.py)."""

import subprocess

import pytest
from code_tools import state
from code_tools.approvals import classifier_facts

from modulus.core.resources.human import asking, unattended
from modulus.core.resources.inbox import TaskInbox, with_inbox
from tests.code_agent.approvals.test_permissions import Person, classifier, code, mode, panes, places, rules, says  # noqa: F401
from tests.code_agent.approvals.test_saved_rules import log
from tests.support.tool_parts import deleted_outside, shell

from code_tools.coordination import rex  # noqa: E402  # isort: skip


@pytest.fixture
def allow(places, monkeypatch):    # noqa: F811
    mode(monkeypatch, "allow")
    return places


def test_allow_covers_what_a_command_is_sure_to_write_inside(allow, classifier):    # noqa: F811
    model = classifier(says("ask"))
    with asking(lambda question, choices: pytest.fail(question)):
        for command in ("cp a b", "make test", "python3 build.py", f"cp a {allow.own}/a && touch {allow.tmp}/x",
                        "cp a b # ok", "npm install 2>&1 | tail -5"):
            assert shell._approve(command) is None, command
            assert (log()[-1]["by"], log()[-1]["outcome"]) == ("mode", "allowed"), command
    assert model.asked == []


def test_an_install_with_make_or_ninja_isnt_sure_to_stay_inside(places):    # noqa: F811
    wrong = [(command, typed) for typed in (False, True) for command, inside in {
        "make install": False, "ninja install": False, "make -j4 install": False, "make all install V=1": False,
        "ninja -C build install": False, "make && sudo make install": False, "make uninstall": False,
        "make install/strip": False, "make -j4 all": True, "ninja test": True, "make installer": True,
    }.items() if classifier_facts.stays_inside(command, typed) is not inside]
    assert not wrong


def test_what_may_write_outside_goes_to_the_model_in_allow_and_then_to_the_person(allow, classifier):    # noqa: F811
    outside = ("cp a ~/.zshrc", "echo x >> ~/.zshrc", "touch $X/a", "make install", "python3 -c 'print(1)'", "cp a b\ncp a ~/x # ok")
    model, person = classifier(says("ask")), Person("no")
    with asking(person):
        for command in outside:
            assert "declined" in (shell._approve(command) or ""), command
    assert [sent["action"]["command"] for sent in model.asked] == list(outside) and len(person.asked) == len(outside)
    model = classifier(says("allow"))
    with asking(lambda question, choices: pytest.fail(question)):
        assert shell._approve("cp a ~/.zshrc") is None
    assert len(model.asked) == 1 and log()[-1]["classifier"]["answer"] == "allow"


def test_without_a_model_the_person_is_asked_in_allow(allow):
    person = Person("no")
    with asking(person):
        assert "declined" in (shell._approve("cp a ~/.zshrc") or "")
    assert len(person.asked) == 1
    assert "no one can approve it here" in (shell._approve("cp a ~/.zshrc") or "")


def test_a_destructive_command_is_the_persons_in_allow_wherever_it_deletes(allow, classifier):    # noqa: F811
    model, person = classifier(says("allow")), Person("no")
    with asking(person):
        assert shell._approve("rm a.txt") and shell._approve("rm ~/x")
    with with_inbox(TaskInbox(lambda *args, **kwargs: None)), unattended():
        assert "waiting" in (shell._approve("rm ~/x") or "")
    assert model.asked == [] and len(person.asked) == 2


def test_a_broad_rule_still_counts_in_allow_and_a_deny_rule_wins(allow, classifier):    # noqa: F811
    model = classifier(says("ask"))
    rules('allow = ["python3"]\ndeny = ["cp *"]\n')
    assert shell._approve("python3 -c 'print(1)'") is None and log()[-1]["by"] == "rule"
    assert "forbids" in (shell._approve("cp a b") or "") and model.asked == []


@pytest.mark.parametrize("policy", ["", "classifier", "deny"])
def test_an_automatic_turn_in_allow_goes_as_in_auto(allow, classifier, monkeypatch, policy):    # noqa: F811
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", policy)
    model, inbox = classifier(says("allow"), says("ask")), TaskInbox(lambda *args, **kwargs: None)
    with with_inbox(inbox), unattended():
        assert shell._approve("cp a b") is None and model.asked == []
        if policy != "deny":
            assert shell._approve("cp a ~/x") is None and len(model.asked) == 1
        assert "waiting for them" in (shell._approve("cp a ~/.zshrc") or "")
    assert len(model.asked) == (0 if policy == "deny" else 2) and len(inbox.kept_questions()) == 1


def test_a_pane_that_opens_starts_in_the_workspace_and_typed_text_may_go_anywhere(allow, panes, classifier):    # noqa: F811
    model = classifier(says("allow"))
    with asking(lambda question, choices: pytest.fail(question)):
        rex.open_terminal("npm run dev")
        assert model.asked == [] and state._rex_panes == {"block:1"}
        rex.open_terminal("cp a ~/.zshrc")
        rex.send_terminal("block:1", "npm run dev")
        assert len(model.asked) == 1
        for text in ("cd ~", "cp a b"):    # the folder is another one by now
            rex.send_terminal("block:1", text)
    assert [sent["action"]["command"] for sent in model.asked] == ["cp a ~/.zshrc", "cp a b"]


def test_typed_text_stays_inside_only_with_whole_paths_or_when_it_runs_the_project(places):    # noqa: F811
    wrong = [text for text, inside in {
        "npm run dev": True, "make test": True, "cd sub && npm test": True, f"touch {places.tmp}/x": True,
        "cp a b": False, "touch x": False, "npm test > x": False, "rm x": False, "python3 build.py": False,
        "npm install x": False, "./run.sh": False, "make -C ~": False, "cd ~ && npm test": False, "/cost": False,
        "curl -o x https://a.b": False, "git commit -m x": False, "bash -c 'touch x'": False, "touch ~/x": False,
        # zsh reads on after a # that's typed
        "npm test # ; touch ~/x": False,
    }.items() if classifier_facts.stays_inside(text, typed=True) is not inside]
    assert not wrong


def test_only_a_real_comment_is_read_past(places):    # noqa: F811
    x = places.me / "x"
    wrong = {}
    for command, expected in {
        "cp a b # ok": ([], True), "# it's fine\ncp a b": ([], True), "cp a b;# a > ~/x": ([], True),
        # What's after it on the next line, or in no comment, still counts
        "cp a b # it's ok\nrm ~/x": ([x], True), "cp a b # ok \\\nrm ~/x": ([x], True),
        "echo '# '; rm ~/x": ([x], True), 'echo "a # b"; rm ~/x': ([x], True), "echo a#b; rm ~/x": ([x], True),
        "echo 'a '#b; rm ~/x": ([x], True), 'echo "\\" # "; rm ~/x': ([x], True),
        "echo \\' # '; rm ~/x\n": ([], True),
        # Not certain, so not read
        "zsh -ic 'npm test # ; touch ~/x'": ([], False), "((sleep #2)); touch ~/x": None,
        "echo \\ #b; rm ~/x": ([], False), "echo $(date) # now": ([], False), "echo $'a\\' # '; rm ~/x": ([], False), "echo \r# ; rm ~/x": None,
        "cat <<'E' # it's\nE\nrm ~/x": ([], False), "echo a \\\n# ; rm ~/x": ([], False),
    }.items():
        paths, sure = classifier_facts.writes_outside(command)
        if expected is None:
            if sure and not paths:
                wrong[command] = paths, sure
        elif (paths, sure) != ([str(path) for path in expected[0]], expected[1]):
            wrong[command] = paths, sure
    assert not wrong


def test_the_shell_agrees_on_what_is_a_comment(tmp_path):
    """Each word a shell prints is there with the comments taken out too, in the shells that commands run in."""
    for command in ("echo a # b", "echo a#b", "echo \\ #b", "echo 'a '#b", "echo a;# b; echo c\necho d", "echo \"a # b\" # c",
                    "echo \\' # '\necho e", "# it's\necho f", "echo a # b \\\necho g", "(echo h)# i"):
        for run in ("bash", "sh"):
            whole, without = (subprocess.run([run, "-c", text], cwd=tmp_path, capture_output=True, text=True).stdout
                              for text in (command, classifier_facts._uncommented(command)))
            assert whole == without, (run, command)


def test_a_delete_that_the_saved_rules_find_outside_isnt_inside_for_the_mode(places):    # noqa: F811
    """`deleted_outside` and `writes_outside` read deletes each in their own way: neither may miss what the other finds."""
    tmp = places.tmp
    (places.repo / "link").symlink_to(places.me)
    missed, found = [], 0
    for command in (
            "rm ~/x", "rm -rf ~/x/*", "rm -rf ..", "rm ../x a", "rmdir ~/x", "unlink ~/x", "shred ~/x", "truncate -s 0 ~/x",
            "rm link/x", "shred link", "rm -- ~/-x", "rm $X", "rm $(cat a)", "rm {~,.}/x", "rm */../../x", "rm .?/x",
            f"rm -rf {tmp}", f"rmdir {tmp}/", f"cd {tmp} && rm -rf .", f"find {tmp} -delete", f"find {tmp} -name x -delete",
            "find ~ -delete", "find . -L -delete", "find -H . -delete", "find -H link -delete", "find .. -exec rm {} +",
            "find . -exec rm ~/x \\;", "find . -execdir rm x \\;", "cd ~ && rm x", "cd sub && rm ../../x", "cd link && rm x",
            "cd -P link; rm ../x", "(cd ~); rm x", "for f in a b; do cd ..; rm x; done", "pushd ~; rm x; popd; rm x",
            "git rm ../x", "git worktree remove ../x", "git -C ~ rm x", "rsync -a --delete a/ ~/x", "ls | xargs rm",
            "ln -s ~ y && rm y/x", "ln -s a y && rm y/x", "cd sub && ln -s .. ../up && rm ../up/x", "ssh host rm x",
            "sudo rm ~/x", "env -C ~ rm x", "bash -c 'rm ~/x'", "bash -c \"bash -c 'rm ~/x'\"", "eval 'rm ~/x'",
            "caffeinate rm ~/x", "echo 'rm ~/x' | sh", "sh <<'E'\nrm ~/x\nE", "echo $(rm ~/x)", "true & rm ~/x",
            "if true; then rm ~/x; fi", "rm a # ok\nrm ~/x", "X=~/x; rm $X", "nice -n 5 rm ~/x", "rm a ~/x > b"):
        outside = deleted_outside(command)
        found += bool(outside)
        if outside and classifier_facts.stays_inside(command):
            missed.append((command, outside))
    assert not missed and found > 45
    # Clearing out a temporary folder or the workspace's own files is no delete outside, to either
    for command in (f"rm -rf {tmp}/x", f"rm -rf {tmp}/*", "rm -rf build", "find . -name x -delete", f"cp a {tmp}"):
        assert not deleted_outside(command) and classifier_facts.stays_inside(command), command


def test_a_setting_that_changes_what_a_program_does_isnt_sure_to_stay_inside(places):    # noqa: F811
    for command in ("npm_config_global=true npm install x", "export npm_config_global=true; npm install x",
                    "env npm_config_global=true npm install x"):
        assert not classifier_facts.stays_inside(command), command
    assert classifier_facts.stays_inside("CI=1 PYTHONPATH=. npm install x")


def test_a_link_that_leads_up_from_where_it_is_made_isnt_sure_to_stay_inside(places):    # noqa: F811
    assert not classifier_facts.stays_inside("cd sub && ln -s .. ../up && touch ../up/x")
    assert classifier_facts.stays_inside("ln -s sub y && touch y/x")


def test_what_would_allow_it_names_the_mode_only_where_that_covers_it(places, monkeypatch):    # noqa: F811
    mode(monkeypatch, "ask")
    assert 'CODE_APPROVALS = "allow"' in (shell._approve("cp a b") or "")
    assert 'CODE_APPROVALS = "allow"' not in (shell._approve("cp a ~/x") or "")
