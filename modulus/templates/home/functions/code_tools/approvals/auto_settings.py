# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the person tells the classifier about their setup: `[auto]` in the home project's permissions.toml, with
`environment`, `allow` and `ask`, each a list of plain sentences (checked in modulus.core.verify.approvals). It's only
something the classifier reads: deny rules, hard limits and secrets are decided before it's asked.
"""

import sys
import threading
import tomllib
from pathlib import Path
from typing import Any

from code_tools.approvals.saved_rules import PERMISSIONS, permission_workspace, user_rules_file, workspace_or_start

# The warnings given, so that each is given once and not for every action
_warned: set[str] = set()
_warning = threading.Lock()


def _warn(text: str) -> None:
    with _warning:
        if text in _warned:
            return
        _warned.add(text)
    print(f"[modulus] warning: {text}", file=sys.stderr)


def _auto(file: Path) -> Any:
    """The file's `auto`, or None. saved_rules.all_rules warns about a file that can't be read."""
    try:
        return tomllib.loads(file.read_text(encoding="utf-8")).get("auto") if file.is_file() else None
    except (OSError, ValueError):
        return None


def person_setup() -> dict[str, Any]:
    """
    The field `person_setup` for the classifier, or nothing when the person wrote none. With a mistake anywhere in the
    table, only the sentences in `ask` count: what's wrong may be what was to limit the others.
    """
    from modulus.core.verify.approvals import AUTO_LISTS, auto_problems

    own = user_rules_file()
    # These may have come with a repository, which mustn't loosen its own approvals
    for folder in (Path.cwd(), permission_workspace() / ".modulus", workspace_or_start() / ".modulus"):
        file = folder / PERMISSIONS
        if file.resolve() != own.resolve() and _auto(file) is not None:
            _warn(f"[auto] in {file} is ignored: it only counts in {own}")
    table = _auto(own)
    if table is None:
        return {}
    if problems := list(auto_problems(table)):
        _warn(f"{own}: {'; '.join(problems)}. Until that's fixed, only the sentences in ask count")
        ask = table.get("ask") if isinstance(table, dict) else None
        sentences = ask if isinstance(ask, list) else [ask]
        table = {"ask": [s for s in sentences if isinstance(s, str) and s.strip()]}
    setup = {key: table[key] for key in AUTO_LISTS if table.get(key)}
    return {"person_setup": setup} if setup else {}
