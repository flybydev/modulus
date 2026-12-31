# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The columns `ps` may list without a question, and commands with the project's own .venv/bin first in PATH: they're the
same commands as without it, and nothing in there stands in for a system command that runs without asking.
"""

import pytest

from modulus.cli.commands.init import HOME_TEMPLATE
from modulus.core.build import load_function
from modulus.core.resources.agent import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
from modulus.core.resources.human import asking
from tests.support.tool_parts import shell

load_function(f"{HOME_TEMPLATE}/functions/code.run_command")    # puts code_tools within reach

from code_tools.approvals import permissions  # noqa: E402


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


# ---------- ps ----------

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


# ---------- the project's own PATH ----------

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
