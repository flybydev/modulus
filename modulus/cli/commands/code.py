# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus` (default command): `modulus run code` in the home project, from whatever folder it's started in, creating the
home project (or adding the code files to an older one) first. Everything else, the setup questions,
--print, --continue, is `modulus run`'s, so any deployment can work like code does.
"""
from pathlib import Path

from modulus.cli.commands.init import HOME_TEMPLATE, init_home, merge_settings, refresh_home
from modulus.cli.commands.run import run

# The home project's flow it runs (flows/code.toml: a terminal chat around flows/coding.toml)
FLOW = "code"
WORK = "coding"


def ensure_code(root: Path) -> None:
    """The home project with the code files and settings in it, added to an older one without changing anything there."""
    if not (root / "flows" / f"{WORK}.toml").is_file() or not (root / "modulus.toml").is_file():
        init_home(root, quiet=True)
    else:
        import sys
        for note in refresh_home(root):
            print(f"[modulus] {note}", file=sys.stderr)
    merged = merge_settings((root / "modulus.toml").read_text(encoding="utf-8"),
                            (HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8"))
    if merged is not None:
        (root / "modulus.toml").write_text(merged[0], encoding="utf-8")


def code(setup: bool = False, open_browser: bool = False, carry_on: bool = False, prompt: str | None = None,
         output_format: str = "text", max_cost: float | None = None, resume_session: bool | str | None = False,
         profile: str | None = None, images: list[str] | None = None, message: str | None = None,
         headless: bool = False, reports_to: str | None = None) -> bool:
    """Set code up when it hasn't been (or with `setup`), then start it: a chat, or one request with `prompt`."""
    import contextlib
    import sys

    # With --print, stdout is for the answer only
    with contextlib.redirect_stdout(sys.stderr) if prompt is not None else contextlib.nullcontext():
        ensure_code(Path.cwd())
    return run(FLOW, open_browser=open_browser, pull=True, prompt=prompt, output_format=output_format,
               max_cost=max_cost, carry_on=carry_on, setup=setup, resume_session=resume_session, profile=profile,
               images=images, message=message, headless=headless, reports_to=reports_to)
