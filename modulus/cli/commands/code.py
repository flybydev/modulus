# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus code`: `modulus run coder` in the home project, from whatever folder it's started in, creating the
home project (or adding the coder's files to an older one) first. Everything else, the setup questions,
-p, --continue, is `modulus run`'s, so any deployment can work like the coder does.
"""
from pathlib import Path
from typing import Optional

from modulus.cli.commands.init import HOME_TEMPLATE, init_home, merge_settings
from modulus.cli.commands.run import run

DEPLOYMENT = "coder"


def ensure_coder(root: Path) -> None:
    """The home project with the coder's files and settings in it, added to an older one without changing anything there."""
    if not (root / "deployments" / f"{DEPLOYMENT}.toml").is_file() or not (root / "modulus.toml").is_file():
        init_home(root, quiet=True)
    merged = merge_settings((root / "modulus.toml").read_text(encoding="utf-8"),
                            (HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8"))
    if merged is not None:
        (root / "modulus.toml").write_text(merged[0], encoding="utf-8")


def code(setup: bool = False, open_browser: bool = False, carry_on: bool = False, prompt: Optional[str] = None,
         output_format: str = "text", max_cost: Optional[float] = None, resume_session: bool | str | None = False,
         profile: Optional[str] = None) -> bool:
    """Set the coder up when it hasn't been (or with `setup`), then start it: a chat, or one request with `prompt`."""
    import contextlib
    import sys

    # With -p, stdout is for the answer only
    with contextlib.redirect_stdout(sys.stderr) if prompt is not None else contextlib.nullcontext():
        ensure_coder(Path.cwd())
    return run(DEPLOYMENT, open_browser=open_browser, pull=True, prompt=prompt, output_format=output_format,
               max_cost=max_cost, carry_on=carry_on, setup=setup, resume_session=resume_session, profile=profile)
