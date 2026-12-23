# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The first-party code pack, built from the home template when it's installed.

The code agent lives once, in the home template (modulus/templates/home). `modulus install code` asks the
registry for it, and a registry entry with `source = "modulus:code"` is answered from the installed Modulus
instead of a folder: its agents, flows, functions, prompts and skills, copied byte for byte, with a pack.toml
that carries the template's [vars] defaults. So the pack can't drift from the template, and there's no copy
to keep in step. The files are copied as they are (not parsed and written again), comments included.
"""

from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
HOME_TEMPLATE = TEMPLATES / "home"
NAME = "code"
VERSION = "0.2.0"
HEADER = f'''[pack]
name = "{NAME}"
version = "{VERSION}"
description = "Modulus's coding agent flow, runnable as a subflow on any repository."
modulus = ">=0.23"

'''


def _vars_block(text: str) -> str:
    """The [vars] table of the template's modulus.toml, as written (up to the next table)."""
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.strip() == "[vars]"), None)
    if start is None:
        return "[vars]\n"
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    return "".join(lines[start:end]).rstrip() + "\n"


def pack_files(home: Path = HOME_TEMPLATE) -> dict[Path, bytes]:
    """{path in the pack: contents} for the code pack, from the home template."""
    files: dict[Path, bytes] = {}
    for path in sorted((home / "agents").glob("code*.toml")):
        files[Path("agents") / path.name] = path.read_bytes()
    # The work (code.coding, which other flows run as a node) and its terminal chat (code.code)
    for name in ("coding.toml", "code.toml"):
        files[Path("flows") / name] = (home / "flows" / name).read_bytes()
    files[Path("functions") / "code.py"] = (home / "functions" / "code.py").read_bytes()
    tools = home / "functions" / "code_tools"
    for path in sorted(tools.rglob("*.py")):
        if "__pycache__" not in path.parts:
            files[Path("functions") / "code_tools" / path.relative_to(tools)] = path.read_bytes()
    prompts = home / "prompts"
    for path in [*sorted(prompts.glob("code*.prompt")), prompts / "unattended_classifier.prompt"]:
        if path.is_file():
            files[Path("prompts") / path.name] = path.read_bytes()
    skills = home / "skills"
    for path in sorted(skills.rglob("*")) if skills.is_dir() else []:
        if path.is_file() and "__pycache__" not in path.parts:
            files[Path("skills") / path.relative_to(skills)] = path.read_bytes()
    readme = TEMPLATES / "packs" / NAME / "README.md"
    if readme.is_file():
        files[Path("README.md")] = readme.read_bytes()
    modulus_toml = (home / "modulus.toml").read_text(encoding="utf-8")
    files[Path("pack.toml")] = (HEADER + _vars_block(modulus_toml)).encode("utf-8")
    return files


def write_pack(dest: Path) -> None:
    """Write the code pack into `dest` (a new folder)."""
    for relative, data in pack_files().items():
        target = dest / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
