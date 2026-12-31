# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The `add_skill` tool: it shows the person what a skill holds, and installs it when they say yes."""

from pathlib import Path

from code_tools.routing import APPROVALS
from code_tools.state import workspace
from modulus.core.resources.human import NoOneToAsk, QuestionWithdrawn
from modulus.core.resources.human import ask_user as ask_person
from modulus.core.resources.tool import function


@function(
    "Install a skill from GitHub (owner/repo[/path]), a git URL, or a local folder. "
    "Always previews the skill and asks the user for approval before installing. "
    "Once installed, call load_skill(name) to use it immediately; it will also be remembered in future sessions.",
    params={
        "source": "GitHub shorthand (owner/repo[/path]), git URL, or local path",
        "skill": "Skill name to install when the source contains several skills (optional)",
        "project": "Install into this workspace's .modulus/skills/ instead of ~/.modulus/skills/ (default false)",
    },
)
def add_skill(source: str, skill: str = "", project: bool = False) -> str:
    from modulus.core.project import home
    from modulus.core.skills import fetch_skills, install_skill

    dest = (workspace() / ".modulus" / "skills") if project else (home() / "skills")
    try:
        with fetch_skills(source) as res:
            if not res.skills:
                if res.problems:
                    first_path, first_err = next(iter(res.problems.items()))
                    return f"No valid skills found in {source} (invalid {first_path.parent.name}: {first_err})."
                return f"No valid skills found in {source}."

            if skill:
                chosen = [f for f in res.skills if f.skill.name == skill.strip()]
                if not chosen:
                    names = ", ".join(f.skill.name for f in res.skills)
                    return f"Skill '{skill}' not found in {source}. Available: {names}"
            elif len(res.skills) == 1:
                chosen = res.skills
            else:
                listing = "\n".join(f"- {f.skill.name}: {f.skill.description}" for f in res.skills)
                return f"Found {len(res.skills)} skills in {source}. Call add_skill again with skill=<name>:\n{listing}"

            item = chosen[0]
            sk = item.skill
            try:
                answer = ask_person(_install_question(res, item, dest), ["yes", "no"]).strip().lower()
            except QuestionWithdrawn as e:
                return f"Skill '{sk.name}' wasn't installed: {e}."
            except NoOneToAsk:
                return (
                    f"Can't install skill '{sk.name}' without asking the user for approval. "
                    f"Ask the user to run `modulus skill add {source}` interactively."
                )
            if answer not in APPROVALS:
                return f"Cancelled: user declined to install skill '{sk.name}'."

            source_info = {
                "source": res.source,
                "url": res.url,
                "commit": res.commit,
                "is_local": res.is_local,
            }
            installed = install_skill(item, dest, source_info, overwrite=True)
            notes = (" Notes: " + "; ".join(res.skipped_plugins)) if res.skipped_plugins else ""
            return (
                f"Installed skill '{sk.name}' to {installed}.{notes} "
                f"You can now call load_skill({sk.name!r}) to use it immediately."
            )
    except Exception as e:
        return f"Failed to add skill from {source}: {e}"


def _install_question(res, item, dest: Path) -> str:
    """What the person is asked before a skill is installed: where it's from, its files, what the audit found, its text."""
    sk = item.skill
    target = dest / sk.name
    rev = f" ({res.commit[:8]})" if res.commit else ""
    loc = f"{res.source} [{item.rel_path}]" if item.rel_path != "." else res.source
    files = sk.files()
    file_lines = ""
    if files:
        entries = [f"  - {f}" + (" [script]" if f in item.scripts else "") for f in files[:20]]
        file_lines = "\nFiles:\n" + "\n".join(entries)
    script_warn = (
        f"\nWarning: contains {len(item.scripts)} script file(s): {', '.join(item.scripts)}"
        if item.scripts else ""
    )
    header = f"Install skill '{sk.name}' into {dest}?"
    if item.audit.ok:
        security_section = "\nSecurity check: passed (no issues found)"
    else:
        security_section = f"\nSECURITY WARNING ({item.audit.summary()}):\n" + item.audit.format_report(indent="  ")
        if item.audit.has_high:
            header = f"SECURITY WARNING: Skill '{sk.name}' has high-risk findings. Install into {dest} anyway?"
    skipped_note = ("\nNotes:\n" + "\n".join(f"  - {n}" for n in res.skipped_plugins)) if res.skipped_plugins else ""
    overwrite_note = f"\nNote: this will overwrite the existing skill at {target}." if target.exists() else ""
    preview = sk.body if len(sk.body) <= 1500 else sk.body[:1500] + "\n... (truncated)"

    return (
        f"{header}\n"
        f"Description: {sk.description}\n"
        f"Source: {loc}{rev}"
        f"{file_lines}{script_warn}{security_section}{skipped_note}{overwrite_note}\n\n"
        f"--- SKILL.md ---\n{preview}\n--- end SKILL.md ---"
    )
