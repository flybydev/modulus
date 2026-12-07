# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus skill` commands: add, list, remove and update skills.
"""
from pathlib import Path
from typing import List, Optional

import typer

from modulus.core.project import PROJECT_FILE, find_root, home
from modulus.core.skills import (
    FetchedSkill,
    audit_skill,
    fetch_skills,
    install_skill,
    list_installed_skills,
    read_skill,
    remove_skill,
    update_skill,
)


def _target_dir(use_project: bool, project_opt: Optional[str] = None) -> Path:
    """Where to install/remove/update skills: ~/.modulus/skills/ by default, or the project's skills/."""
    if not use_project:
        return home() / "skills"
    if project_opt:
        return Path(project_opt).resolve() / "skills"
    cwd = Path.cwd().resolve()
    root = find_root(None)
    if (root / PROJECT_FILE).is_file() and root.resolve() != home().resolve():
        return root / "skills"
    # Outside a Modulus project (e.g. a normal git repo), use .modulus/skills which the coder reads
    return cwd / ".modulus" / "skills"


def _print_preview(fetched: FetchedSkill, source: str, commit: Optional[str]) -> None:
    sk = fetched.skill
    typer.echo(f"\nSkill: {sk.name}")
    typer.echo(f"Description: {sk.description}")
    rev = f" ({commit[:8]})" if commit else ""
    loc = f"{source} [{fetched.rel_path}]" if fetched.rel_path != "." else source
    typer.echo(f"Source: {loc}{rev}")

    files = sk.files()
    if files:
        typer.echo("Files:")
        for f in files:
            tag = "  [script]" if f in fetched.scripts else ""
            typer.echo(f"  - {f}{tag}")
    if fetched.scripts:
        typer.echo(f"Note: contains {len(fetched.scripts)} script file(s): {', '.join(fetched.scripts)}")

    if fetched.audit.ok:
        typer.echo("Security check: passed (no issues found)")
    else:
        typer.echo(f"SECURITY WARNING: {fetched.audit.summary()}:")
        typer.echo(fetched.audit.format_report(indent="  "))

    typer.echo("\n--- SKILL.md ---")
    typer.echo(sk.body)
    typer.echo("--- end SKILL.md ---\n")


def skill_add(
    source: str,
    skill_name: Optional[str] = None,
    use_project: bool = False,
    yes: bool = False,
    force: bool = False,
    allow_risky: bool = False,
    project_opt: Optional[str] = None,
) -> bool:
    """Fetch a skill from GitHub, a git URL, or a local path, preview it, and install it."""
    try:
        with fetch_skills(source) as res:
            for note in res.skipped_plugins:
                typer.echo(f"Note: {note}")
            for path, problem in res.problems.items():
                typer.echo(f"Skipped invalid skill ({path.parent.name}): {problem}", err=True)

            if not res.skills:
                typer.echo(f"No valid skills found in {source}.", err=True)
                return False

            chosen: List[FetchedSkill]
            if skill_name:
                chosen = [f for f in res.skills if f.skill.name == skill_name]
                if not chosen:
                    names = ", ".join(f.skill.name for f in res.skills)
                    typer.echo(f"Skill '{skill_name}' not found in {source}. Available: {names}", err=True)
                    return False
            elif len(res.skills) == 1:
                chosen = res.skills
            else:
                typer.echo(f"Found {len(res.skills)} skills in {source}:")
                for f in res.skills:
                    typer.echo(f"  - {f.skill.name}: {f.skill.description}")
                typer.echo("\nPass --skill <name> to install one of them.")
                return False

            dest = _target_dir(use_project, project_opt)
            source_info = {
                "source": res.source,
                "url": res.url,
                "commit": res.commit,
                "is_local": res.is_local,
            }

            installed_any = False
            for item in chosen:
                _print_preview(item, res.source, res.commit)
                confirmed = False
                if item.audit.has_high and not allow_risky:
                    if yes:
                        typer.echo(
                            f"Refusing to install '{item.skill.name}': high-severity security findings detected "
                            f"(pass --allow-risky to override).",
                            err=True,
                        )
                        return False
                    if not typer.confirm(
                        f"WARNING: '{item.skill.name}' has high-severity security findings. Install anyway?",
                        default=False,
                    ):
                        typer.echo("Cancelled.")
                        continue
                    confirmed = True
                target = dest / item.skill.name
                overwrite = force
                if target.exists() and not overwrite:
                    if yes:
                        typer.echo(f"Skill '{item.skill.name}' already exists at {target} (use --force to overwrite).", err=True)
                        return False
                    if not typer.confirm(f"Skill '{item.skill.name}' already exists at {target}. Overwrite?"):
                        typer.echo("Cancelled.")
                        continue
                    overwrite = True
                elif not yes and not confirmed:
                    if not typer.confirm(f"Install '{item.skill.name}' into {dest}?"):
                        typer.echo("Cancelled.")
                        continue

                path = install_skill(item, dest, source_info, overwrite=overwrite)
                typer.echo(f"Installed '{item.skill.name}' to {path}")
                installed_any = True
            return installed_any
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        return False


def skill_list(project_opt: Optional[str] = None) -> bool:
    """List installed skills and where they came from."""
    cwd = Path.cwd().resolve()
    root = Path(project_opt).resolve() if project_opt else find_root(None)
    project = root if (root / PROJECT_FILE).is_file() else None
    extra = []
    if project is None and (cwd / ".modulus" / "skills").is_dir():
        extra.append(str(cwd / ".modulus" / "skills"))

    items = list_installed_skills(project=project, extra=extra)
    if not items:
        typer.echo("No skills installed.")
        return True

    for item in items:
        src = item["source"]
        origin = ""
        if src and src.get("source"):
            rev = f"@{src['commit'][:8]}" if src.get("commit") else ""
            origin = f"  [{src['source']}{rev}]"
        typer.echo(f"  {item['name']} ({item['scope']}){origin}")
        typer.echo(f"    {item['description']}")
    return True


def skill_remove(name: str, use_project: bool = False, project_opt: Optional[str] = None) -> bool:
    """Remove an installed skill."""
    dest = _target_dir(use_project, project_opt)
    try:
        removed = remove_skill(name, dest)
        typer.echo(f"Removed '{name}' from {removed}")
        return True
    except Exception as e:
        typer.echo(f"Error: {e}", err=True)
        return False


def skill_update(
    name: Optional[str] = None,
    use_project: bool = False,
    allow_risky: bool = False,
    project_opt: Optional[str] = None,
) -> bool:
    """Update one or all tracked skills in the target skills folder."""
    dest = _target_dir(use_project, project_opt)
    if not dest.is_dir():
        typer.echo(f"No skills folder at {dest}.")
        return True

    names = [name] if name else sorted(p.name for p in dest.iterdir() if p.is_dir() and not p.name.startswith("."))
    if not names:
        typer.echo(f"No skills in {dest}.")
        return True

    ok = True
    for n in names:
        try:
            updated, msg = update_skill(n, dest, allow_risky=allow_risky)
            typer.echo(f"  {n}: {msg}")
            if not updated and msg.startswith("blocked by security check"):
                ok = False
        except Exception as e:
            typer.echo(f"  {n}: error: {e}", err=True)
            ok = False
    return ok


def skill_verify(
    name: Optional[str] = None,
    use_project: bool = False,
    project_opt: Optional[str] = None,
) -> bool:
    """Audit one or all installed skills for prompt injection and malicious patterns."""
    cwd = Path.cwd().resolve()
    root = Path(project_opt).resolve() if project_opt else find_root(None)
    project = root if (root / PROJECT_FILE).is_file() else None
    extra = []
    if project is None and (cwd / ".modulus" / "skills").is_dir():
        extra.append(str(cwd / ".modulus" / "skills"))
    if (cwd / ".claude" / "skills").is_dir():
        extra.append(str(cwd / ".claude" / "skills"))

    if name:
        wanted = name.strip()
        if use_project:
            dest = _target_dir(True, project_opt)
            folder = dest / wanted
            if not folder.is_dir():
                typer.echo(f"Error: skill '{name}' not found in {dest}.", err=True)
                return False
            folders = [(folder, "project")]
        else:
            matches = [item for item in list_installed_skills(project=project, extra=extra) if item["name"] == wanted]
            if not matches:
                typer.echo(f"Error: skill '{name}' not found.", err=True)
                return False
            folders = [(m["folder"], m["scope"]) for m in matches]
        ok = True
        for folder, scope in folders:
            try:
                sk = read_skill(folder)
            except Exception as e:
                typer.echo(f"Error: {e}", err=True)
                return False
            audit = audit_skill(sk)
            typer.echo(f"{sk.name} ({scope}: {folder}): {audit.summary()}")
            if not audit.ok:
                typer.echo(audit.format_report(indent="  "))
            if audit.has_high:
                ok = False
        return ok

    items = list_installed_skills(project=project, extra=extra)
    if not items:
        typer.echo("No skills installed.")
        return True

    ok = True
    for item in items:
        sk = read_skill(item["folder"])
        audit = audit_skill(sk)
        typer.echo(f"  {sk.name} ({item['scope']}): {audit.summary()}")
        if not audit.ok:
            typer.echo(audit.format_report(indent="    "))
        if audit.has_high:
            ok = False
    return ok
