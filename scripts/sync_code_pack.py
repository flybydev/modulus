# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Generate nodes/code from modulus/templates/home so the first-party code pack and the home template
never drift. Edit modulus/templates/home, then run `python scripts/sync_code_pack.py`. Pass --check
in CI / scripts/check.sh to verify nodes/code is up to date without modifying anything.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import tomlkit

REPO_ROOT = Path(__file__).resolve().parent.parent
HOME_TEMPLATE = REPO_ROOT / "modulus" / "templates" / "home"
PACK_DIR = REPO_ROOT / "nodes" / "code"

MANAGED_DIRS = ("agents", "flows", "functions", "prompts", "skills")

PACK_HEADER = """\
[pack]
name = "code"
version = "0.2.0"
description = "Modulus's coding agent flow, runnable as a subflow on any repository."
modulus = ">=0.23"

"""


def _expected_files() -> dict[Path, bytes]:
    """Return {relative_path: expected_bytes} for every file managed in nodes/code."""
    files: dict[Path, bytes] = {}

    for p in sorted((HOME_TEMPLATE / "agents").glob("code*.toml")):
        files[Path("agents") / p.name] = p.read_bytes()

    # The work (code.coding, which other flows run as a node) and its terminal chat (code.code)
    for name in ("coding.toml", "code.toml"):
        files[Path("flows") / name] = (HOME_TEMPLATE / "flows" / name).read_bytes()

    code_py = HOME_TEMPLATE / "functions" / "code.py"
    files[Path("functions") / "code.py"] = code_py.read_bytes()

    tools_dir = HOME_TEMPLATE / "functions" / "code_tools"
    for p in sorted(tools_dir.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        files[Path("functions") / "code_tools" / p.relative_to(tools_dir)] = p.read_bytes()

    prompts_dir = HOME_TEMPLATE / "prompts"
    for p in sorted(prompts_dir.glob("code*.prompt")):
        files[Path("prompts") / p.name] = p.read_bytes()
    classifier = prompts_dir / "unattended_classifier.prompt"
    if classifier.is_file():
        files[Path("prompts") / classifier.name] = classifier.read_bytes()

    skills_dir = HOME_TEMPLATE / "skills"
    if skills_dir.is_dir():
        for p in sorted(skills_dir.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                files[Path("skills") / p.relative_to(skills_dir)] = p.read_bytes()

    files[Path("pack.toml")] = _render_pack_toml().encode("utf-8")
    return files


def _render_pack_toml() -> str:
    """Build nodes/code/pack.toml with [vars] defaults copied from modulus/templates/home/modulus.toml."""
    doc = tomlkit.parse((HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8"))
    raw_vars = doc.unwrap().get("vars", {})
    out = tomlkit.document()
    vars_table = tomlkit.table()
    for key, value in raw_vars.items():
        vars_table.add(key, value)
    out.add("vars", vars_table)
    return PACK_HEADER + tomlkit.dumps(out)


def _actual_managed_files() -> set[Path]:
    """Return relative paths currently present in nodes/code under managed locations."""
    found: set[Path] = set()
    if (PACK_DIR / "pack.toml").is_file():
        found.add(Path("pack.toml"))
    for folder in MANAGED_DIRS:
        base = PACK_DIR / folder
        if not base.is_dir():
            continue
        for p in base.rglob("*"):
            if p.is_file() and "__pycache__" not in p.parts:
                found.add(p.relative_to(PACK_DIR))
    return found


def sync(check: bool = False) -> list[str]:
    """Sync nodes/code from modulus/templates/home, or return out-of-date paths when check=True."""
    expected = _expected_files()
    actual = _actual_managed_files()
    drifted: list[str] = []

    for rel, content in sorted(expected.items()):
        dest = PACK_DIR / rel
        if not dest.is_file() or dest.read_bytes() != content:
            drifted.append(str(rel))
            if not check:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)

    for rel in sorted(actual - set(expected)):
        drifted.append(str(rel))
        if not check:
            (PACK_DIR / rel).unlink()

    return drifted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync nodes/code from modulus/templates/home.")
    parser.add_argument("--check", action="store_true", help="Exit non-zero if nodes/code is out of date.")
    args = parser.parse_args(argv)
    drifted = sync(check=args.check)
    if args.check:
        if drifted:
            print("nodes/code is out of date with modulus/templates/home; run python scripts/sync_code_pack.py:")
            for path in drifted:
                print(f"  {path}")
            return 1
        return 0
    if drifted:
        print(f"Synced {len(drifted)} file(s) to nodes/code.")
    else:
        print("nodes/code is already up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
