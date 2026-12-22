# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus guide`: how an agent uses Modulus, and a Claude Code skill that reads it.

The skill is a stub that tells Claude to run `modulus guide`, so the guide always matches the
installed Modulus rather than the version the skill was written with.
"""

import os
import shutil
from importlib import resources
from pathlib import Path

import typer

# Marks a skill this command wrote, so it never overwrites or removes someone else's
MARKER = '<!-- Installed by "modulus guide --install-claude". Remove it with "modulus guide --remove-claude". -->'

SKILL = f"""---
name: modulus
description: Use Modulus, the framework for LLM agents and flows declared in TOML (modulus.toml, agents/, flows/). Use when running or supervising a Modulus session or flow, answering its approvals, running `modulus -p` jobs, checking or migrating a Modulus project, or building with Modulus Flow.
---
{MARKER}

Run `modulus guide` and follow the guide it prints. The guide comes from the installed Modulus, so it
describes the commands available in that version.

If `modulus guide` fails, the installed Modulus predates it: start with `modulus --help` and
`modulus COMMAND --help`.
"""


def guide_text() -> str:
    return resources.files("modulus.cli").joinpath("guide.md").read_text(encoding="utf-8")


def claude_skill_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home() / ".claude") / "skills" / "modulus"


def _ours(folder: Path) -> bool:
    skill = folder / "SKILL.md"
    try:
        return MARKER in skill.read_text(encoding="utf-8")
    except OSError:
        return False


def guide(install_claude: bool = False, remove_claude: bool = False) -> bool:
    """Print the guide, or install or remove the Claude Code skill; False on failure."""
    folder = claude_skill_dir()
    if install_claude:
        if folder.exists() and not _ours(folder):
            typer.echo(f"{folder} holds a skill Modulus didn't install: move it away first.")
            return False
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(SKILL, encoding="utf-8")
        typer.echo(f"Installed the modulus skill for Claude Code in {folder}.")
        return True
    if remove_claude:
        if not folder.exists():
            typer.echo("The modulus skill for Claude Code isn't installed.")
            return True
        if not _ours(folder):
            typer.echo(f"{folder} holds a skill Modulus didn't install: leaving it.")
            return False
        shutil.rmtree(folder)
        typer.echo(f"Removed the modulus skill from {folder}.")
        return True
    typer.echo(guide_text(), nl=False)
    return True
