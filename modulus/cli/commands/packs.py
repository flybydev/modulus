# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""CLI commands for installing, configuring and removing packs."""
import importlib.util
from pathlib import Path

import typer

from modulus.core.packs.installer import PACKS_DIR, PackError, install_from_lock, install_pack, remove_pack
from modulus.core.project import PROJECT_FILE, load_project
from modulus.editor.document import update_table


def _write_packs(project_root: Path, packs: dict[str, str]) -> None:
    path = project_root / PROJECT_FILE
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    path.write_text(update_table(text, "packs", packs), encoding="utf-8")


def install(pack: str | None = None) -> bool:
    """Install a pack ('name' or 'name@version'), or restore everything pinned in modulus.lock."""
    root = Path.cwd()
    try:
        if pack is None:
            installed = install_from_lock(root)
            if not installed:
                typer.echo("No packs pinned in modulus.lock.")
                return True
            for entry in installed:
                typer.echo(f"Installed pack '{entry.name}' {entry.version} into packs/{entry.name}/.")
            return True
        entry = install_pack(root, pack, write_packs=_write_packs)
        typer.echo(f"Installed pack '{entry.name}' {entry.version} into packs/{entry.name}/.")
        return True
    except PackError as e:
        typer.echo(str(e), err=True)
        return False


def remove(name: str) -> bool:
    """Remove an installed pack from packs/<name>/, modulus.toml, and modulus.lock."""
    root = Path.cwd()
    try:
        if not remove_pack(root, name, write_packs=_write_packs):
            typer.echo(f"Pack '{name}' is not installed.", err=True)
            return False
        typer.echo(f"Removed pack '{name}'.")
        return True
    except PackError as e:
        typer.echo(str(e), err=True)
        return False


def pack_setup(name: str) -> bool:
    """Run an installed pack's setup.py hook: setup(project, log)."""
    root = Path.cwd()
    pack_dir = root / PACKS_DIR / name
    if not pack_dir.is_dir():
        typer.echo(f"Pack '{name}' is not installed. Run `modulus install {name}` first.", err=True)
        return False
    setup_path = pack_dir / "setup.py"
    if not setup_path.is_file():
        typer.echo(f"Pack '{name}' has no setup step.")
        return True
    try:
        spec = importlib.util.spec_from_file_location(f"modulus_pack_setup_{name}", setup_path)
        if spec is None or spec.loader is None:
            typer.echo(f"Setup for pack '{name}' failed: could not load {setup_path}.", err=True)
            return False
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        hook = getattr(module, "setup", None)
        if not callable(hook):
            typer.echo(f"Setup for pack '{name}' failed: setup.py defines no callable setup(project, log).", err=True)
            return False
        project = load_project(root)
        hook(project, typer.echo)
        return True
    except Exception as e:
        typer.echo(f"Setup for pack '{name}' failed: {e}", err=True)
        return False
