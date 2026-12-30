# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The [auto] table of the home project's permissions.toml: what the person tells the model that decides for them."""

import os
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from modulus.core.project import Project, home

PERMISSIONS = "permissions.toml"
AUTO_LISTS = ("environment", "allow", "ask")
# They're sent with every action the model judges
MOST_SENTENCES, MOST_CHARS = 20, 300


def auto_problems(table: Any) -> Iterator[str]:
    """What's wrong with an [auto] table, one sentence for each problem."""
    if not isinstance(table, dict):
        yield f"auto must be a table: [auto], with lists of sentences called {', '.join(AUTO_LISTS)}"
        return
    for key, value in table.items():
        if key not in AUTO_LISTS:
            yield f"[auto] has unknown key {key!r}; allowed keys are {', '.join(AUTO_LISTS)}"
        elif not isinstance(value, list) or not all(isinstance(s, str) and s.strip() for s in value):
            yield f'[auto] {key} must be a list of sentences, like {key} = ["..."]'
        else:
            if len(value) > MOST_SENTENCES:
                yield f"[auto] {key} has {len(value)} sentences: keep it to {MOST_SENTENCES}, as each action is sent with them"
            if longest := max((len(s) for s in value if len(s) > MOST_CHARS), default=0):
                yield f"[auto] {key} has a sentence of {longest} characters: keep each to {MOST_CHARS}"


def verify_permissions(project: Project) -> Iterator[str]:
    """Problems with [auto] in the project's permissions.toml, which only counts in the home project."""
    file = Path(project.root) / PERMISSIONS
    if not file.is_file():
        return
    try:
        data = tomllib.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        yield f"{PERMISSIONS}: can't be read, so nothing in it counts: {e}"
        return
    if "auto" not in data:
        return
    if file.resolve() != (home() / PERMISSIONS).resolve():
        yield f"{PERMISSIONS}: [auto] only counts in the home project's file: move it to {home() / PERMISSIONS}"
        return
    for problem in auto_problems(data["auto"]):
        yield f"{PERMISSIONS}: {problem}"


def ignored_in_workspace(project: Project) -> str:
    """
    A warning about [auto] in the workspace's own rules (`<workspace>/.modulus/permissions.toml`), or "". It isn't one of
    the project's files, so it's no problem of the project: a repository someone else wrote mustn't make it invalid.
    """
    workspace = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
    file = workspace / ".modulus" / PERMISSIONS
    own = home() / PERMISSIONS
    # The project's own file has its problems told by verify_permissions
    if not file.is_file() or file.resolve() in (own.resolve(), (Path(project.root) / PERMISSIONS).resolve()):
        return ""
    try:
        found = "auto" in tomllib.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return f"{file} can't be read, so nothing in it counts: {e}"
    return f"[auto] in {file} is ignored: it only counts in {own}" if found else ""
