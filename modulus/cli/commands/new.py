# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from pathlib import Path

from modulus.cli.output import print_error
from modulus.core.parser import NAME_PATTERN
from modulus.core.project import relative_path

FLOW = """[flow]
description = "{description}"
"""


def new_flow(name: str, description: str = "") -> bool:
    """Create flows/<name>.toml with nothing in it yet, to fill in with `modulus config <name>`."""
    if not NAME_PATTERN.match(name):
        print_error(f"'{name}' isn't a valid name: use letters, digits, - and _")
        return False
    path = Path(relative_path("flow", name))
    if path.exists():
        print_error(f"There's already a flow called {name} ({path.resolve()})")
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(FLOW.format(description=description.replace("\\", "\\\\").replace('"', '\\"')), encoding="utf-8")
    print(f"Created {path.resolve()}")
    return True
