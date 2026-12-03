# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from pathlib import Path

from colorama import Fore, Style

from modulus.core.parser import NAME_PATTERN
from modulus.core.project import relative_path

DEPLOYMENT = """[deployment]
description = "{description}"
"""


def new_deployment(name: str, description: str = "") -> bool:
    """Create deployments/<name>.toml with nothing in it yet, to fill in with `modulus config <name>`."""
    if not NAME_PATTERN.match(name):
        print(f"{Fore.RED}'{name}' isn't a valid name: use letters, digits, - and _{Style.RESET_ALL}")
        return False
    path = Path(relative_path("deployment", name))
    if path.exists():
        print(f"{Fore.RED}There's already a deployment called {name} ({path.resolve()}){Style.RESET_ALL}")
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEPLOYMENT.format(description=description.replace("\\", "\\\\").replace('"', '\\"')), encoding="utf-8")
    print(f"Created {path.resolve()}")
    return True
