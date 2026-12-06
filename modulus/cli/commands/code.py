# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus code`: the coder (the home project's `coder` deployment) on the folder it's started in.

Interactive by default. `--continue` carries on the last conversation in this folder (the coding
agents' conversation memory is kept on disk). `-p "..."` runs one request without a chat and prints
the answer, for scripts and CI; text piped in is added to the request.
"""
import contextlib
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Optional

from modulus.cli.commands.init import HOME_TEMPLATE, init_home, merge_settings
from modulus.cli.commands.run import run
from modulus.cli.setup import needs_setup, run_setup

DEPLOYMENT = "coder"
# The last session in each folder, for --continue
SESSIONS = Path(".modulus") / "coder" / "sessions.json"


def ensure_coder(root: Path) -> None:
    """The home project with the coder's files and settings in it, added to an older one without changing anything there."""
    if not (root / "deployments" / f"{DEPLOYMENT}.toml").is_file() or not (root / "modulus.toml").is_file():
        init_home(root, quiet=True)
    merged = merge_settings((root / "modulus.toml").read_text(encoding="utf-8"),
                            (HOME_TEMPLATE / "modulus.toml").read_text(encoding="utf-8"))
    if merged is not None:
        (root / "modulus.toml").write_text(merged[0], encoding="utf-8")


def session_for(workspace: str, carry_on: bool) -> str:
    """This folder's last session (to carry on), or a new one, remembered as this folder's last."""
    try:
        sessions = json.loads(SESSIONS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        sessions = {}
    session = sessions.get(workspace) if carry_on else None
    if session is None:
        session = secrets.token_hex(6)
        sessions[workspace] = session
        SESSIONS.parent.mkdir(parents=True, exist_ok=True)
        SESSIONS.write_text(json.dumps(sessions, indent=1), encoding="utf-8")
    return session


def piped_input(wait: float = 0.5) -> str:
    """
    Text piped in (`git diff | modulus code -p ...`), or "" when there's none. Standard input that isn't a
    terminal isn't always a pipe with something in it (cron, CI, a parent process holding it open), so
    it's only read when something arrives within `wait` seconds or it's already at its end.
    """
    if sys.stdin is None or sys.stdin.closed or sys.stdin.isatty():
        return ""
    try:
        sys.stdin.fileno()
    except (OSError, ValueError, AttributeError):
        return sys.stdin.read()          # text held in memory (no file to wait on): all there already
    try:
        import select
        ready, _, _ = select.select([sys.stdin], [], [], wait)
    except (ValueError, OSError):
        return ""
    return sys.stdin.read() if ready else ""


def headless(prompt: str, session: str, output_format: str, max_cost: Optional[float]) -> bool:
    """One request through the coder without a chat: print the answer (or JSON), True when it worked."""
    from modulus.core.live import LiveDeployment, ReloadError

    # Only the answer goes to stdout, for scripts to read; anything printed on the way goes to stderr
    with contextlib.redirect_stdout(sys.stderr):
        try:
            deployment = LiveDeployment(DEPLOYMENT, Path(".")).start()
        except ReloadError as e:
            print("The coder can't start:\n" + "\n".join(f"  {p}" for p in e.problems), file=sys.stderr)
            return False
        node = next(n.name for n in deployment.nodes_of("terminal"))
        event = deployment.new_event(node)
        event.max_cost = max_cost
        deployment.push(node, prompt, session, None, event)
    if output_format == "json":
        print(json.dumps({"response": event.response, "error": event.error, "cost": round(event.cost, 6),
                          "session_id": session, "trace": event.trace}, default=str))
    elif event.error:
        print(event.error.get("message", "failed"), file=sys.stderr)
    else:
        print(event.response or "")
    return not event.error


def code(setup: bool = False, open_browser: bool = False, carry_on: bool = False, prompt: Optional[str] = None,
         output_format: str = "text", max_cost: Optional[float] = None) -> bool:
    """Set the coder up when it hasn't been (or with `setup`), then start it: a chat, or one request with `prompt`."""
    root = Path.cwd()
    # With -p, stdout is for the answer only
    with contextlib.redirect_stdout(sys.stderr) if prompt is not None else contextlib.nullcontext():
        ensure_coder(root)
    if setup or needs_setup(root):
        if sys.stdin.isatty() and prompt is None:
            run_setup(root)
        elif setup:
            print("`modulus code --setup` asks questions, so it needs a terminal")
            return False
        else:
            print("The coder isn't set up yet: run `modulus code` in a terminal to answer a few questions. "
                  "Using the settings in modulus.toml for now.", file=sys.stderr)
    session = session_for(os.environ.get("MODULUS_CWD", str(root)), carry_on)
    if prompt is not None:
        piped = piped_input()
        if piped.strip():
            prompt = f"{prompt}\n\n## Input\n\n{piped}"
        return headless(prompt, session, output_format, max_cost)
    return run(DEPLOYMENT, open_browser=open_browser, pull=True, session_id=session)
