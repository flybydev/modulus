# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus guide`: the guide for agents that use Modulus, and the Claude Code skill that points to it."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import modulus.cli.commands  # noqa: F401
from modulus.cli import main as cli_main


@pytest.fixture
def claude_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(path))
    return path


def test_guide_prints_the_guide():
    result = CliRunner().invoke(cli_main.app, ["guide"])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("# Using Modulus from an agent")
    for command in ("modulus events", "modulus answer", "modulus -p", "modulus migrate", "modulus verify"):
        assert command in result.output


def test_install_claude_writes_a_skill_that_runs_the_guide(claude_dir: Path):
    result = CliRunner().invoke(cli_main.app, ["guide", "--install-claude"])
    assert result.exit_code == 0, result.output
    skill = (claude_dir / "skills" / "modulus" / "SKILL.md").read_text()
    assert skill.startswith("---\nname: modulus\ndescription: ")
    assert "`modulus guide`" in skill and "modulus guide --remove-claude" in skill
    assert str(claude_dir / "skills" / "modulus") in result.output
    # Installing again rewrites it in place
    assert CliRunner().invoke(cli_main.app, ["guide", "--install-claude"]).exit_code == 0


def test_install_claude_leaves_a_skill_it_did_not_write(claude_dir: Path):
    folder = claude_dir / "skills" / "modulus"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: modulus\n---\nmine\n")
    result = CliRunner().invoke(cli_main.app, ["guide", "--install-claude"])
    assert result.exit_code == 1
    assert (folder / "SKILL.md").read_text().endswith("mine\n")
    assert CliRunner().invoke(cli_main.app, ["guide", "--remove-claude"]).exit_code == 1
    assert (folder / "SKILL.md").exists()


def test_remove_claude_removes_the_skill(claude_dir: Path):
    runner = CliRunner()
    assert runner.invoke(cli_main.app, ["guide", "--install-claude"]).exit_code == 0
    result = runner.invoke(cli_main.app, ["guide", "--remove-claude"])
    assert result.exit_code == 0, result.output
    assert not (claude_dir / "skills" / "modulus").exists()
    # Nothing to remove is not an error
    assert runner.invoke(cli_main.app, ["guide", "--remove-claude"]).exit_code == 0
