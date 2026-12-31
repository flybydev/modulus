# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Which shell commands run without a question, and what an answer or a rule allows of the others, also with the project's own
.venv/bin first in PATH.
"""
import pytest
from code_tools.approvals import permissions
from code_tools.shell.commands import _only_reads

from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking
from tests.support.tool_parts import code, shell


@pytest.mark.parametrize("command, safe", [
    ("git diff --stat", True), ("ls -la | head -3", True), ("python -m pytest -q", True),
    ("PYTHONPATH=. pytest -q", True), ("uv run pytest -q", True), ("git log --oneline -5 && git status", True),
    ("rm -rf pkg", False), ("echo hi > /etc/f", False), ("python script.py", False), ("git commit -m x", False),
    ("git push", False), ("find . -delete", False), ("cat $(ls)", True), ("sed -i '' s/a/b/ f", False),
    ("LD_PRELOAD=x ls", False), ("npm install", False), ("npm test", True),
])
def test_which_commands_run_without_asking(command, safe):
    assert code("command_is_safe")(command) is safe


@pytest.mark.parametrize("command, reads", [
    ("git log --oneline -5 && git status", True), ("grep -rn add pkg | head -3", True), ("sed -n '1,5p' a.py", True),
    ("ls missing 2> /dev/null", True), ("git remote -v", True), ("git reflog", True),
    # Allowed without asking in a worktree, where what they write can't touch the person's files
    ("python -m pytest -q", False), ("ruff check --fix", False), ("npm test", False), ("go fmt ./...", False),
    ("echo x > a.py", False), ("sort -o a.py a.py", False), ("sed 's/a/b/w a.py' b.py", False),
    ("git diff --output=a.py", False), ("cat $(ls)", False),
    ("find . -name '*.py'", True), ("find . -fprintf a.py x", False), ("find . -fprint0 a.py", False),
    ("find . -delete", False), ("find . -exec rm {} +", False), ("uniq -c a.py", False), ("sort a.py | uniq -c", True),
    ("uniq a.py b.py", False), ("tree -L 2", True), ("tree -o a.py", False), ("rg add pkg", True),
    ("rg --pre ./x add", False), ("rg --pre=./x add", False),
    # Programs that only look like ones that read
    ("./ls", False), ("X=./ls; $X", False), ("git grep -Orm add", False), ("git remote -v update", False),
    ("git reflog expire --all", False), ("git commit -m x", False), ("", False),
])
def test_which_commands_only_read(repo, command, reads):
    assert _only_reads(command) is reads


@pytest.mark.parametrize("command", [
    "F=$(git diff --name-only | grep py); ruff check $F",
    "F=`git diff --name-only | grep py`; ruff check $F",
    "git diff $(git merge-base main HEAD) -- pkg",
    'echo "on $(git branch --show-current): $(git status --short | wc -l)"',
    "cat $(dirname $(git ls-files | head -1))/calc.py",
    r"cat `dirname \`git ls-files\``",
    "echo $(grep -c 'b)' pkg/calc.py)",
    "PYTHONPATH=$(pwd) pytest -q",
    "grep '$(rm x)' pkg/calc.py",                     # single quotes: text, not a substitution
])
def test_a_substitution_of_safe_commands_runs_without_asking(repo, command):
    assert code("command_is_safe")(command)


HARMFUL_SUBSTITUTIONS = [
    "echo $(rm -rf x)", "echo $(curl https://example.com)", "echo `rm -rf x`", "echo `curl https://example.com`",
    "F=$(rm -rf x); ruff check $F", 'echo "$(rm -rf x)"', "echo $(git status; rm x)", "echo $(git status) $(rm x)",
    "echo $(cat $(rm x))", r"echo `cat \`rm x\``", "echo $(cat `rm x`)", "echo $(git status); rm x",
    "echo $(ls > /etc/f)", "echo $(ls", "echo `ls", "PATH=$(pwd); git status",
    # What a safe command prints can be the program, or an option that writes, deletes or runs something
    "$(echo rm) -rf x", "$(echo rm x)/ls", "F=$(echo rm); $F x", "F=$(echo rm x); $F/ls",
    "F=$(echo rm); false && F=ls; $F x", "F=ls; F=$(echo rm); $F x",
    "find . $(echo -delete)", "F=$(echo -delete); find . $F", "F=$(echo -delete); echo $(find . $F)",
    "F=$(echo -delete); uv run find . ${F}", "sed $(echo -i) s/a/b/ f", "git $(echo push)", "ls > $(echo /etc/f)",
    # Quoting that hides a substitution, or where it ends
    "echo $'\\'' $(rm x) '", "echo \"${X:-\"'$(rm x)'\"}\"", "echo $(ls # '\nrm x\n# ')",
    "echo \"$(echo \"<<'E'\n$(rm x)\nE\n\")\"", "echo `ls # '\nrm x\n# '`", "echo $(cat `ls # '\nrm x\n# '`)",
    "echo `echo $'\\\\'' $(rm x) '`",
    # Arithmetic runs substitutions in single quotes, and in a variable's value
    "echo $['$(touch x)']", "echo \"$['$(touch x)']\"", "F=$(echo 'a[$(touch x)]'); echo $[F]",
    "F=`echo 'a[$(touch x)]'`; echo $[F]", "F=$(echo 'a[$(touch x)]'); echo $((F))",
]


def test_a_substitution_that_could_do_harm_still_asks(repo):
    wrong = []
    for command in HARMFUL_SUBSTITUTIONS:
        code("_approved").clear()
        try:
            safe = code("command_is_safe")(command)
        except Exception as e:
            safe = repr(e)
        if safe:
            wrong.append(f"{command!r}: {safe}")
    assert not wrong, "should ask (command_is_safe False):\n" + "\n".join(wrong)


def test_a_saved_approval_does_not_cover_what_a_substitution_adds(repo, tmp_path, monkeypatch):
    _allow(repo, tmp_path, monkeypatch, allow='["git push", "make *"]')
    safe = code("command_is_safe")
    assert safe("git push") and safe("echo $(make version)")
    assert not safe("git push $(echo --force)") and not safe("F=$(echo --force); git push $F")


@pytest.mark.parametrize("command", ["echo $(git log -1)", "echo `git log -1`", "echo $(cat $(git log -1))",
                                     "git log $(git merge-base main HEAD)"])
def test_deny_rules_reach_into_substitutions(repo, tmp_path, monkeypatch, command):
    _allow(repo, tmp_path, monkeypatch, allow="[]", deny='["git log"]')
    with pytest.raises(ValueError, match="forbids this command"):
        code("run_command")(command)


@pytest.mark.parametrize("before", ["cd ${D:-.} && ", "# publish\n", "echo \"$((1 + 2))\"; "])
def test_deny_rules_hold_beside_a_substitution_that_cannot_be_read(repo, tmp_path, monkeypatch, before):
    _allow(repo, tmp_path, monkeypatch, allow="[]", deny='["git push --force"]')
    assert code("denied_by")(before + 'git push --force origin "$(git branch --show-current)"') == "git push --force"


@pytest.mark.parametrize("command", ["echo $(cat .env)", "echo `cat .env`", 'echo "$(<.env)"'])
def test_a_secret_file_in_a_substitution_asks(repo, command):
    (repo / ".env").write_text("KEY=hidden\n")
    asked = []
    with asking(lambda question, choices: asked.append(question) or "no"):
        with pytest.raises(ValueError):
            code("run_command")(command)
    assert len(asked) == 1 and ".env" in asked[0] and "Run this command" not in asked[0]


def test_other_commands_ask_and_can_be_allowed_for_the_session(repo):
    asked = []

    def person(question, choices):
        asked.append(question)
        return choices[1]   # "yes, for this session"
    with asking(person):
        assert code("run_command")("touch a.txt").startswith("exit code 0")
        assert code("run_command")("touch b.txt").startswith("exit code 0")
    assert len(asked) == 1 and "$ touch a.txt" in asked[0]
    with pytest.raises(ValueError, match="no one can approve it here"):
        code("run_command")("mkdir new")
    with asking(lambda q, c: "no, use git mv"), pytest.raises(ValueError, match="said: no, use git mv"):
        code("run_command")("mkdir new")


def test_dont_ask_again_covers_the_subcommand_not_the_whole_program(repo):
    offered = []

    def person(question, choices):
        offered.append((question.rsplit("\n\n", 1)[1], choices[1]))
        return choices[1]              # "yes, for this session"
    with asking(person):
        code("run_command")("git config --get user.name || true")
        code("run_command")("git config --get user.email || true")    # same program and subcommand: no question
        code("run_command")("git tag v1")                              # another subcommand: asked again
        code("run_command")("touch a.txt")
        code("run_command")("touch b.txt")                             # a file isn't a subcommand: no question
    assert offered == [(f"Needs your approval: `{key}`", f"yes, for this session: `{key}` with any arguments") for key in
                       ("git config", "git tag", "touch")]


def test_permission_rules_allow_and_deny_commands_and_always_allow_saves_one(repo, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(home)
    monkeypatch.setenv("MODULUS_HOME", str(home))
    monkeypatch.setenv("CODE_APPROVALS", "ask")    # auto mode sets `make *` aside
    safe = code("command_is_safe")
    assert not safe("make build")
    (home / "permissions.toml").write_text(f'allow = ["npm install"]\ndeny = ["git push --force*"]\n\n'
                                           f'[workspace."{repo.resolve()}"]\nallow = ["make *"]\n')
    assert safe("make build") and safe("npm install left-pad") and not safe("npm publish")
    assert safe("git status && make test")
    # A team's own rules in the repository count too
    (repo / ".modulus").mkdir()
    (repo / ".modulus/permissions.toml").write_text('deny = ["make deploy*"]\n')
    with pytest.raises(ValueError, match="forbids this command"):
        code("run_command")("git status; git push --force origin main")
    with pytest.raises(ValueError, match="make deploy"):
        code("run_command")("make deploy")

    # "yes, always" saves the rule for the person, and keeps what was in the file
    with asking(lambda question, choices: choices[2]):
        assert "exit code" in code("run_command")("touch made.txt")
    saved = (home / "permissions.toml").read_text()
    assert 'deny = ["git push --force*"]' in saved and '"touch"' in saved
    assert safe("touch other.txt")


HEREDOC_RUN = "python3 - <<'E'\nprint('hi')\nrm -rf /\nE"


def _allow(repo, tmp_path, monkeypatch, allow='["python3 *", "cat *"]', deny="[]"):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(home)
    (home / "permissions.toml").write_text(f"allow = {allow}\ndeny = {deny}\n")
    monkeypatch.setenv("CODE_APPROVALS", "ask")    # auto mode sets rules this broad aside


@pytest.mark.parametrize("command", [
    HEREDOC_RUN,
    "python3 - <<E\nprint(1)\nE",
    'python3 - <<"E"\nprint(1)\nE',
    "python3 - <<-E\nprint(1)\n\tE",
    "python3 - > out.txt <<'E'\nprint(1)\nE",
    "python3 script.py > out.txt 2>&1",
    "python3 script.py >> pkg/out.txt 2>/dev/null",
    "python3 script.py > /dev/null",
    "python3 script.py < pkg/calc.py",
])
def test_heredocs_and_redirects_inside_the_workspace_follow_the_program(repo, tmp_path, monkeypatch, command):
    _allow(repo, tmp_path, monkeypatch)
    assert code("command_is_safe")(command)


@pytest.mark.parametrize("command", [
    "python3 - <<'E'\nprint(1)\nE\nrm x",             # a command after the body
    "python3 - <<'E'\nprint(1)",                      # never closed
    "python3 - <<E\n$(touch x)\nE",                   # unquoted: the body would run it
    "echo \"<<E\"\nrm x\nE",                          # inside quotes it isn't a here-document
    "ruby - <<'E'\nputs 1\nE",                        # program not allowed
    "python3 s.py > /etc/passwd",
    "python3 s.py > ../outside.txt",
    "python3 s.py > $HOME/x",
    "python3 s.py > .git/config",
    "python3 s.py < /etc/passwd",
    "python3 s.py <<< hi",
    "python3 'unclosed",
])
def test_heredocs_and_redirects_elsewhere_still_ask(repo, tmp_path, monkeypatch, command):
    _allow(repo, tmp_path, monkeypatch)
    assert not code("command_is_safe")(command)


@pytest.mark.parametrize("command", [
    "bash <<'E'\nrm -rf ~\nE",
    "sh <<E\nrm -rf ~\nE",
])
def test_heredoc_fed_to_a_shell_with_a_dangerous_body_still_asks(repo, tmp_path, monkeypatch, command):
    _allow(repo, tmp_path, monkeypatch, allow='["bash *", "bash", "sh *", "sh"]')
    assert code("dangerous_reason")(command)
    assert not code("command_is_safe")(command)


@pytest.mark.parametrize("name", ["IFS", "CDPATH", "BASH_ENV", "ENV", "PROMPT_COMMAND", "PS4", "SHELLOPTS",
                                  "BASHOPTS", "GLOBIGNORE"])
def test_shell_behavior_variable_assignments_are_kept(repo, tmp_path, monkeypatch, name):
    _allow(repo, tmp_path, monkeypatch)
    monkeypatch.delenv(name, raising=False)
    assert not code("command_is_safe")(f"{name}=x; python3 s.py")


def test_deny_rules_and_dangerous_commands_beat_heredoc_and_redirect_allowance(repo, tmp_path, monkeypatch):
    _allow(repo, tmp_path, monkeypatch, allow='["python3 *", "rm *"]', deny='["python3 evil*"]')
    with pytest.raises(ValueError, match="forbids this command"):
        code("run_command")("python3 evil.py > out.txt")
    with pytest.raises(ValueError, match="forbids this command"):
        code("run_command")("python3 evil.py <<'E'\nx\nE")
    assert not code("command_is_safe")("rm -rf / > out.txt")
    asked = []
    with asking(lambda q, c: asked.append(q) or "no"):
        with pytest.raises(ValueError):
            code("run_command")("rm -rf / > out.txt")
    assert asked


def test_a_variable_holding_a_literal_path_resolves_to_its_program(repo, tmp_path, monkeypatch):
    _allow(repo, tmp_path, monkeypatch, allow="[]")
    safe = code("command_is_safe")
    assert safe("PY=/usr/bin/python3; $PY -m pytest -q")
    assert safe("PY=.venv/bin/python && ${PY} -m pytest")
    assert not safe("PY=/usr/bin/python3; $PY -c 'print(1)'")
    assert not safe("PY=/usr/bin/curl; $PY -m pytest evil")
    assert not safe("PY='$(touch x)'; $PY -m pytest")
    assert not safe("PATH=/tmp/evil; git status")
    assert not safe("X=1; $UNSET -m pytest")


def test_a_chained_command_asks_about_each_part_that_needs_approval(repo):
    asked = []

    def person(question, choices):
        asked.append((question, choices))
        return choices[1]              # "yes, for this session"
    with asking(person):
        code("run_command")("git add pkg/calc.py && git commit -qm one --allow-empty")
    question, choices = asked[0]
    covers = "`git add`, `git commit` with any arguments"
    assert choices == ["yes", f"yes, for this session: {covers}", f"yes, always in this workspace: {covers}", "no",
                       f"yes, always in every project: {covers}"]
    assert "Needs your approval: `git add`, `git commit`" in question
    # Both are allowed now: the same chain runs without asking
    with asking(lambda q, c: pytest.fail("asked again")):
        code("run_command")("git add pkg/calc.py && git commit -qm two --allow-empty")

    # With `git add` allowed but not `git commit`, the question names the commit, and nothing else
    code("_approved").clear()
    code("_approved").add("git add")
    asked.clear()
    with asking(lambda q, c: asked.append((q, c)) or "no"):
        with pytest.raises(ValueError, match="declined"):
            code("run_command")("git add pkg/calc.py && git commit -qm three --allow-empty")
    assert asked[0][0].endswith("Needs your approval: `git commit`")
    assert asked[0][1][1] == "yes, for this session: `git commit` with any arguments"
    # A part that can't be approved for good (a risky environment setting) is allowed for the session at most, with
    # that very setting
    asked.clear()
    with asking(lambda q, c: asked.append((q, c)) or "no"):
        with pytest.raises(ValueError):
            code("run_command")("PATH=/tmp/evil:$PATH git status")
    assert asked[0][1] == ["yes", "yes, for this session: `PATH=/tmp/evil:$PATH git status` with any arguments", "no"]


@pytest.mark.parametrize("command", [
    "git status\nrm -rf pkg",                      # a line break is a separator for the shell
    "git diff;\ntouch x",
    "GIT_EXTERNAL_DIFF='touch x' git diff",        # settings that make an allowed program run something else
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.pager GIT_CONFIG_VALUE_0='touch x' git log",
    "LD_PRELOAD=/tmp/x.so git status",
])
def test_an_allowed_command_cant_carry_another_past_the_question(repo, command):
    assert not code("command_is_safe")(command)


def test_line_breaks_inside_quotes_and_harmless_settings_still_run_without_asking(repo):
    safe = code("command_is_safe")
    assert safe('git log --grep "first line\nsecond line"')
    assert safe("PYTHONPATH=. python -m pytest -q")
    assert safe("git status\n\ngit diff")


def test_worktree_permissions_persist_under_origin_workspace(repo, tmp_path, monkeypatch):
    from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    wt1.mkdir()
    wt2.mkdir()
    monkeypatch.chdir(tmp_path)  # home project dir holding permissions.toml

    tok_orig = ORIGIN_WORKSPACE.set(str(repo))
    tok_ws = WORKSPACE_OVERRIDE.set(str(wt1))
    try:
        code("save_rule")("make build")
    finally:
        WORKSPACE_OVERRIDE.reset(tok_ws)

    # A second run in a different temporary worktree still sees the rule saved under origin repo
    tok_ws2 = WORKSPACE_OVERRIDE.set(str(wt2))
    try:
        assert code("command_is_safe")("make build")
    finally:
        WORKSPACE_OVERRIDE.reset(tok_ws2)
        ORIGIN_WORKSPACE.reset(tok_orig)


def test_an_approval_names_the_command_and_a_short_place_for_the_chat_to_show(repo):
    from modulus.core.resources.human import question_info

    seen = []

    def person(question, choices):
        seen.append((question, question_info()))
        return "no"
    with asking(person):
        code("_approve")("mkdir build && touch build/x")
    question, info = seen[0]
    approval = info["approval"]
    assert approval["command"] == "mkdir build && touch build/x"
    assert approval["where"] == repo.name and approval["needs"] and "touch" in approval["needs"]
    assert f"Run this command in {repo.name}?" in question


@pytest.mark.parametrize("snippet, asks", [
    ("print(grant.key, f().key, a.b.pem)", False),
    ("x = (grant\n     .key)", False),
    ("é = 'ü'; print(é, grant.key)", False),
    ("open('grant.key')", True),
    ('open("./grant.key")', True),
    ("from pathlib import Path\nprint((Path('x') / 'grant.key').read_text(), grant.key)", True),
    ("import os; os.system('cat server.key')", True),
    ("open('''\nserver.key'''.strip())", True),
    ("open(f'{grant}.key')", True),
    ("open('server' + '.key')", True),
    ("print(grant.key)  # from server.key", True),
    ("print(grant.key", True),              # doesn't parse
    ("x = 1 #\ropen('a'); grant.key", True),
])
def test_an_attribute_in_python_code_is_told_from_a_file_that_may_hold_secrets(snippet, asks):
    import shlex

    assert bool(shell.command_action(f"/usr/bin/python3 -c {shlex.quote(snippet)}").secrets) is asks
    # In a command that is more than the snippet, or that the shell reads first, every such name counts
    for command in (f"python3 -c {shlex.quote(snippet)}; cat grant.key", "cat grant.key", "cat ./grant.key",
                    'python3 -c "print(grant.key)"', "python3 - <<'E'\nprint(grant.key)\nE",
                    "node -c 'grant.key'", "python3 grant.key"):
        assert shell.command_action(command).secrets, command


# The columns `ps` may list without a question, and commands with the project's own .venv/bin first in PATH: they're the same
# commands as without it, and nothing in there stands in for a system command that runs without asking.

def program(file, says="stand-in"):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(f"#!/bin/sh\necho {says}\n")
    file.chmod(0o755)


@pytest.fixture
def venv(repo):
    folder = repo / ".venv/bin"
    for name in ("python", "pytest"):
        program(folder / name)
    return folder


@pytest.mark.parametrize("command", [
    "ps", "ps aux", "ps -ef", "ps -axo pid,etime,command", "ps -Ao pid,ppid,pcpu,etime,time,command -r", "ps -o ppid=,etime= -p 30662",
    "ps -p 12 -o pid,etime,rss", "ps -p 12,13 -o etime", "ps -o pid -o etime", "ps aux --sort=-rss -o user",
    "ps -A -o pid,rss,command | grep x", "ps axo pid,lstart,stat", "ps aux --sort=-rss", "ps -eo user,args"])
def test_ps_with_columns_runs_without_asking(repo, command):
    assert shell.command_is_safe(command)


@pytest.mark.parametrize("command", [
    "ps e", "ps -E", "ps eww", "ps auxe", "ps auxeww", "ps -axE", "ps -p 12 eww", "ps -Eo pid", "ps -axo pid,etime e", "ps e -o pid",
    "ps -o pid,etime -E", "ps -o pid,environ", "ps -o env", "ps -o etime=E", "ps -o pid etime", "ps -po etime", "ps -to e", "ps eo pid",
    "ps axeo pid,etime", "ps -C o user", "ps -C -o user", "ps -p -o user", "ps U -o user", "ps -t o user", "ps --pid -o user",
    "ps -o pid -o e", "ps -o $X", "ps -o pid,$X", "ps -o pid $X", "ps -o $(cat x)"])
def test_ps_asks_before_it_can_show_an_environment(repo, command):
    if "$X" in command:
        command = f"for X in e; do {command}; done"
    assert not shell.command_is_safe(command) and not shell._only_reads(command)


@pytest.mark.parametrize("command", [
    "PATH=VENV:$PATH pytest -q", 'PATH="VENV:$PATH" python -m pytest', "PATH=VENV:${PATH} ls", "CI=1 PATH=VENV:$PATH pytest",
    "P=VENV; PATH=$P:$PATH pytest", "cd pkg && PATH=VENV:$PATH pytest", "PATH=VENV:$PATH git status | head"])
def test_the_projects_own_environment_in_path_changes_nothing_about_asking(venv, command):
    assert shell.command_is_safe(command.replace("VENV", str(venv)))


@pytest.mark.parametrize("command", [
    "PATH=OUT:$PATH pytest", "PATH=VENV:OUT:$PATH pytest", "PATH=OUT:VENV:$PATH pytest", "PATH=VENV pytest", "PATH=$PATH:VENV:$PATH pytest",
    "PATH=.venv/bin:$PATH pytest", "PATH=VENV/../../tools:$PATH pytest", "PATH='VENV:$PATH' pytest", "PATH=VENV:\\$PATH pytest",
    "PATH=OUT PATH=VENV:$PATH pytest", "PATH=VENV:$PATH:. pytest", "PATH=VENV:$PATHS pytest", "PATH=VENV:$PATH", "PATH=VENV:$PATH; pytest",
    "PATH=VENV:$PATH LD_PRELOAD=x pytest", "PATH=VENV:$PATH rm x", "PATH=VENV:$PATH cd OUT && git status", "PATH=REPO/pkg:$PATH pytest"])
def test_any_other_path_and_any_other_command_still_asks(repo, venv, tmp_path, command):
    program(tmp_path / "out/pytest")
    program(repo / "tools/pytest")
    command = command.replace("VENV", str(venv)).replace("OUT", str(tmp_path / "out")).replace("REPO", str(repo))
    assert not shell.command_is_safe(command)


@pytest.mark.parametrize("linked", [".venv", ".venv/bin"])
def test_an_environment_that_is_a_link_to_another_place_asks(repo, tmp_path, linked):
    program(tmp_path / "out/bin/pytest")
    (repo / linked).parent.mkdir(exist_ok=True)
    (repo / linked).symlink_to(tmp_path / "out" / linked.removeprefix(".venv").strip("/"))
    assert not shell.command_is_safe(f"PATH={repo}/.venv/bin:$PATH pytest")


def test_a_worktree_may_use_the_environment_of_the_checkout_it_came_from(repo, venv, tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    inside, origin = WORKSPACE_OVERRIDE.set(str(tree)), ORIGIN_WORKSPACE.set(str(repo))
    try:
        assert shell.command_is_safe(f"PATH={venv}:$PATH pytest")
        program(venv / "ls")
        assert not shell.command_is_safe(f"PATH={venv}:$PATH ls")
    finally:
        WORKSPACE_OVERRIDE.reset(inside)
        ORIGIN_WORKSPACE.reset(origin)


def test_a_yes_for_a_script_covers_it_with_the_projects_own_environment(venv):
    with_path = f"PATH={venv}:$PATH scripts/check.sh"
    assert not shell.command_is_safe(with_path) and shell.command_action(with_path).keys == ("check.sh",)
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('allow = ["check.sh"]\ndeny = ["git push"]\n')
    assert shell.command_is_safe(with_path) and shell.command_is_safe(f"{with_path} fast")
    assert not shell.command_is_safe(f"PATH=/tmp/evil:$PATH {'scripts/check.sh'}")
    assert shell.denied_by(f"PATH={venv}:$PATH git push") == "git push"


@pytest.mark.parametrize("folder", [".venv/bin", "node_modules/.bin"])
def test_a_program_in_the_projects_environment_doesnt_stand_in_for_a_system_command(repo, venv, folder, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    commands = ["ls", "git status", f"PATH={venv}:$PATH ls", "echo x | head", "for f in a; do ls; done", "FOO=bar ls", "cat $(ls)"]
    assert all(map(shell.command_is_safe, commands)) and shell._only_reads("ls")
    for name in ("ls", "git", "head"):
        program(repo / folder / name)
    assert not any(map(shell.command_is_safe, commands)) and not shell._only_reads("ls")
    file = permissions._user_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text('allow = ["ls"]\n')
    assert not shell.command_is_safe("ls")
    assert not any(map(shell.command_is_safe, ["timeout 5 ls", "env ls", "nice ls", "uv run ls"]))
    # By its own path it isn't looked up, the project's tools are meant to be there, and other commands go on
    assert shell.command_is_safe("/bin/ls") and shell.command_is_safe("pytest -q") and shell.command_is_safe("wc -l x")

    asked = []
    with asking(lambda question, choices: asked.append(choices) or "yes, for this session: `ls`"):
        assert "stand-in" in shell.run_command("ls")
        assert "stand-in" in shell.run_command("ls")
    # A saved rule wouldn't count, so it isn't offered
    assert asked == [["yes", "yes, for this session: `ls`", "no"]]
