# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus` (default command): `modulus run modulus` in the home project, from whatever folder it's started in, creating
the home project (or adding its new files to an older one) first. Everything else, the setup questions,
--print, --continue, is `modulus run`'s, so any deployment can work like it does.
"""
import os
import sys
from pathlib import Path

from modulus.cli.commands.init import HOME_TEMPLATE, home_notes, init_home, merge_settings, refresh_home
from modulus.cli.commands.run import run
from modulus.core.sessions.store import find_session, list_sessions

# The home project's flow it runs (flows/modulus.toml: a terminal chat around flows/working.toml)
FLOW = "modulus"
# The coding chat (flows/code.toml), which was the default before 0.56: what starts a worker runs it
CODING_CHAT = "code"
WORK = "coding"


def ensure_code(root: Path) -> None:
    """The home project with the code files and settings in it, added to an older one without changing anything there."""
    if not (root / "flows" / f"{WORK}.toml").is_file() or not (root / "modulus.toml").is_file():
        init_home(root, quiet=True)
    else:
        for note in refresh_home(root):
            print(f"[modulus] {note}", file=sys.stderr)
    merged = merge_settings((root / "modulus.toml").read_text(encoding="utf-8"),
                            (HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8"))
    if merged is not None:
        (root / "modulus.toml").write_text(merged[0], encoding="utf-8")


def _default_flow(root: Path, carry_on: bool, resume: bool | str | None) -> str:
    """The flow `modulus` runs: its own, or the coding chat for a conversation that was started there."""
    # An older home whose files couldn't be updated, because another session uses it or the person's edits to
    # functions/code.py collide with this version's (refresh_home said which)
    functions = root / "functions" / "code.py"
    missing = f"flows/{FLOW}.toml" if not (root / "flows" / f"{FLOW}.toml").is_file() else \
        "the new functions in functions/code.py" if functions.is_file() and \
        "code_tools.coordination.job" not in functions.read_text(encoding="utf-8") else None
    if missing:
        print(f"[modulus] the home project doesn't have {missing} yet: running `modulus run {CODING_CHAT}`",
              file=sys.stderr)
        return CODING_CHAT
    if not carry_on and not resume:
        return FLOW
    workspace = os.environ.get("MODULUS_CWD", os.getcwd())
    own, coding = list_sessions(FLOW, workspace), list_sessions(CODING_CHAT, workspace)
    if isinstance(resume, str) and resume not in ("", "pick"):
        # Its number in the list means one of its own; an id can be from either
        elsewhere = not find_session(own, resume) and bool(find_session(coding, resume))
        return CODING_CHAT if elsewhere else FLOW
    return CODING_CHAT if coding and not own else FLOW


def code(setup: bool = False, open_browser: bool = False, carry_on: bool = False, prompt: str | None = None,
         output_format: str = "text", max_cost: float | None = None, resume_session: bool | str | None = False,
         profile: str | None = None, images: list[str] | None = None, message: str | None = None,
         headless: bool = False, reports_to: str | None = None, flow: str | None = None,
         approvals: str | None = None, chat_name: str | None = None) -> bool:
    """
    Set the home project up when it hasn't been (or with `setup`), then start its chat, or one request with `prompt`.
    `flow` is the flow to run instead of the default one. A chat without a terminal (`modulus start`) is a worker
    somebody supervises, so it runs the coding chat.
    """
    import contextlib

    # With --print, stdout is for the answer only
    with contextlib.redirect_stdout(sys.stderr) if prompt is not None else contextlib.nullcontext():
        ensure_code(Path.cwd())
    chosen = flow or (CODING_CHAT if headless else _default_flow(Path.cwd(), carry_on, resume_session))
    # Taken when the chat shows them (its full screen covers what was printed before it); kept while nobody watches
    root = Path.cwd()
    notes = None if prompt is not None or headless else lambda: home_notes(root)
    return run(chosen, open_browser=open_browser, pull=True, prompt=prompt, output_format=output_format,
               max_cost=max_cost, carry_on=carry_on, setup=setup, resume_session=resume_session, profile=profile,
               images=images, message=message, headless=headless, reports_to=reports_to, notes=notes,
               approvals=approvals, chat_name=chat_name)
