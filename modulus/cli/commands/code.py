# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus code`: the coder (the home project's `coder` deployment) on the folder it's started in."""
import sys
from pathlib import Path

from modulus.cli.commands.init import HOME_TEMPLATE, init_home, merge_settings
from modulus.cli.commands.run import run
from modulus.cli.setup import needs_setup, run_setup

DEPLOYMENT = "coder"


def ensure_coder(root: Path) -> None:
    """The home project with the coder's files and settings in it, added to an older one without changing anything there."""
    if not (root / "deployments" / f"{DEPLOYMENT}.toml").is_file() or not (root / "modulus.toml").is_file():
        init_home(root, quiet=True)
    merged = merge_settings((root / "modulus.toml").read_text(encoding="utf-8"),
                            (HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8"))
    if merged is not None:
        (root / "modulus.toml").write_text(merged[0], encoding="utf-8")


def code(setup: bool = False, open_browser: bool = False) -> bool:
    """Set the coder up when it hasn't been (or with `setup`), then start it."""
    root = Path.cwd()
    ensure_coder(root)
    if setup or needs_setup(root):
        if sys.stdin.isatty():
            run_setup(root)
        elif setup:
            print("`modulus code --setup` asks questions, so it needs a terminal")
            return False
        else:
            print("The coder isn't set up yet: run `modulus code` in a terminal to answer a few questions. "
                  "Using the settings in modulus.toml for now.")
    return run(DEPLOYMENT, open_browser=open_browser, pull=True)
