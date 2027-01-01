# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus run`: which flow and which conversation it's for, then serving the flow (cli/serve.py) with its terminal chat,
or sending it one request (cli/headless.py), and starting again after a /restart or /update.
"""
import contextlib
import json
import os
import signal
import sys
import threading
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from colorama import Fore, Style
from colorama import init as colorama_init

from modulus.cli.headless import headless_flow, piped_input
from modulus.cli.output import print_error
from modulus.cli.pick import choose_flow, runnable_flows
from modulus.cli.serve import Runner, load_sdks_once_up, running, start_flows
from modulus.core import settings
from modulus.core.project import PROJECT_FILE, Project, home, load_project, relative_path
from modulus.core.sessions.store import (
    address_of,
    find_session,
    list_sessions,
    record_session,
    saved_session,
    session_for,
    session_label,
)
from modulus.core.text import numbered

colorama_init()

# What a chat's /restart leaves for the chat it starts (TerminalChat.session_settings, as JSON). In the environment
# rather than the command line, which other users can see: a /set value may be a key
RESTART_ENV = "MODULUS_RESTART_SETTINGS"


def run(deployment_name: str | None = None, open_browser: bool = True, pull: bool = True,
        everything: bool = False, session_id: str | None = None, prompt: str | None = None,
        output_format: str = "text", max_cost: float | None = None, carry_on: bool = False,
        setup: bool = False, resume_session: bool | str | None = False, profile: str | None = None,
        images: list[str] | None = None, message: str | None = None, headless: bool = False,
        reports_to: str | None = None, notes: Callable[[], list[str]] | None = None,
        approvals: str | None = None, chat_name: str | None = None) -> bool:
    """
    Serve a flow's triggers (the named flow, or one the user picks from those with triggers; with
    `everything`, all of them): pull the Ollama models its agents need, serve its HTTP triggers on
    their ports, open the chat page, and chat in the terminal if it has a terminal chat. With
    `everything`, a flow with problems is skipped and the others start. Returns False if none started.

    They run in one process, and every port serves the same chat page (at /), which can talk to any
    of them. While they run, `modulus apply` and the editor's Apply button reload them from the files
    on disk (see modulus.core.serving.live), and start flows that aren't running yet.

    With `prompt` (-p), it sends one request through the flow instead (without its triggers and
    replies), prints the answer (or JSON with `output_format`) and exits; text piped in is added to
    it. `carry_on` (--continue) carries on the last conversation with this flow in the folder the
    command was started in. A project with a [setup] table asks its questions the first time (or with
    `setup`).

    `reports_to` (--reports-to) is the id, or a unique prefix, of the live session the terminal chat reports to.
    `notes` gives the lines the terminal chat shows the person as it opens (called when it does); in the home project,
    what its last update left to say unless given. `approvals` (--approvals) is what /approvals would set in the flow's
    chat, for this session. `chat_name` (--name) is what people and other sessions may call the terminal chat.
    """
    kept = take_restart_settings()
    # With -p, stdout is for the answer alone
    said_to = sys.stderr if prompt is not None else sys.stdout
    if approvals is not None and everything:
        print_error("--approvals is for one flow's session: name the flow instead of --all")
        return False
    if reports_to is not None:
        reports_to = _coordinator(reports_to, said_to)
        if reports_to is None:
            return False
    if chat_name is not None:
        from modulus.core.sessions.addresses import name_problem
        if problem := name_problem(chat_name):
            print_error(f"--name: {problem}", said_to)
            return False
    if not Path(PROJECT_FILE).is_file():
        print(f"No {PROJECT_FILE} in this directory. Run `modulus example <folder>` to create a project.")
        return False
    with contextlib.redirect_stdout(said_to):
        if not setup_if_needed(setup, interactive=prompt is None):
            return False
    try:
        project = load_project(".", profile=profile)
    except ValueError as e:
        print_error(e, said_to)
        return False

    if deployment_name is None and (prompt is not None or carry_on and not everything):
        served = [] if everything else runnable_flows(project)
        if len(served) != 1:
            print("Name the flow to send the request to: modulus run <flow> -p \"...\"", file=sys.stderr)
            return False
        deployment_name = served[0]
    folder = os.environ.get("MODULUS_CWD", os.getcwd())
    if prompt is not None:
        assert deployment_name is not None
        if not _can_ask(project, deployment_name, approvals):
            return False
        return headless_flow(deployment_name, _with_piped(prompt),
                             session_id or session_for(deployment_name, folder, carry_on),
                             output_format, max_cost, profile=profile, images=images)
    if everything:
        names = _every_flow(project)
    else:
        name = _flow_to_serve(project, deployment_name, approvals)
        if name is None:
            return False
        names = [name]
        session_id = _session_to_open(name, folder, session_id, resume_session, carry_on)
        if reports_to is not None:
            from modulus.core.sessions.reports import circle
            if why := circle(address_of(saved_session(name, folder, session_id)) or session_id, reports_to):
                print_error(f"--reports-to: {why}. It's the conversation being carried on.")
                return False
    if not names:
        return False

    runner = Runner(pull, profile=profile)
    if not _start(runner, project, names, kept):
        return False
    _announce(runner, open_browser)
    terminals = [(name, node.name) for name, live in runner.lives.items() for node in running(live).nodes_of("terminal")]
    if not runner.servers and not terminals and not runner.scheduled():
        return True

    # Treat `kill` like Ctrl+C so the servers shut down cleanly
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)

    chat = None
    try:
        if terminals:
            # A terminal node: chat here, while any api and web nodes are served in the background
            from modulus.terminal import TerminalChat
            name, node = terminals[0]
            root = Path.cwd()
            if notes is None and not headless and root.resolve() == home().resolve():
                from modulus.cli.commands.init import home_notes
                notes = lambda: home_notes(root)  # noqa: E731
            if len(terminals) > 1:
                print(f"{Fore.YELLOW}Several flows have a terminal chat; chatting with {name}.{Style.RESET_ALL}")
            chat = TerminalChat(runner.lives[name], node, session_id=session_id, first_message=message,
                                headless=headless, reports_to=reports_to, notes=notes, name=chat_name or "")
            if kept:
                chat.restore_session_settings(kept)
            closed = threading.Event()
            load_sdks_once_up(chat, list(runner.lives.values()), closed)
            try:
                chat.run()
            finally:
                closed.set()
        else:
            runner.wait()
    except KeyboardInterrupt:
        print("Shutting down...")
        chat = None
    finally:
        runner.stop()
    if chat is not None and chat.restart_argv:
        _restart(chat.restart_argv, chat.session_settings(), update_first=chat.update_first)
    return True


# ----------------------------
# What to run
# ----------------------------

def _coordinator(wanted: str, said_to: TextIO) -> str | None:
    """The id of the live session --reports-to names. None, and says why, when there's none."""
    from modulus.core.sessions.bus import find_live_session
    coordinator, problem = find_live_session(wanted) if wanted.strip() else (None, "Give the session's id.")
    if coordinator is None:
        print_error(f"--reports-to: {problem}", said_to)
        return None
    return str(coordinator["session_id"])


def setup_if_needed(setup: bool, interactive: bool) -> bool:
    """Ask the project's [setup] questions the first time (or when asked to again). False: they can't be asked."""
    from modulus.cli.setup import run_setup
    from modulus.core.setup_detect import needs_setup, setup_config
    root = Path.cwd()
    if setup and setup_config(root) is None:
        print("This project has no [setup] table in modulus.toml, so there's nothing to set up")
        return False
    if not (setup or needs_setup(root)):
        return True
    if interactive and sys.stdin.isatty():
        run_setup(root)
        return True
    if setup:
        print("Setting up asks questions, so it needs a terminal")
        return False
    print("This project isn't set up yet: run it in a terminal to answer a few questions. Using the settings "
          "in modulus.toml for now.", file=sys.stderr)
    return True


def _can_ask(project: Project, name: str, approvals: str | None) -> bool:
    """Whether flow `name` is there for a -p request, with the approvals it was given set. False says why on stderr."""
    if name not in project.flows:
        error = project.errors.get(relative_path("flow", name))
        print(error or f"There's no flow {name} (flows/{name}.toml)", file=sys.stderr)
        return False
    return approvals is None or _set_approvals(project, name, approvals, sys.stderr)


def _with_piped(prompt: str) -> str:
    piped = piped_input()
    if not piped.strip():
        return prompt
    # Named as what the request is about, so "this" in the request reads as the piped text
    return f"{prompt}\n\n## Input piped to this request (what it refers to)\n\n{piped}"


def _every_flow(project: Project) -> list[str]:
    """The flows --all serves, saying which are left out."""
    for path, error in project.errors.items():
        if path.startswith("flows/"):
            print_error(f"Skipping {path}: {error}")
    names = runnable_flows(project)
    if not names:
        print_error("This project has no flows with triggers to run.")
    return names


def _flow_to_serve(project: Project, name: str | None, approvals: str | None) -> str | None:
    """The flow named, or the one the person picks, with the approvals it was given set. None says why."""
    name = choose_flow(project, name, "run")
    if name is None:
        return None
    if not project.flow_triggers(name):
        print_error(f"Flow {name} has no triggers, so there's nothing to serve: add a trigger node, "
                    f"or send it one request with -p")
        return None
    if approvals is not None and not _set_approvals(project, name, approvals, sys.stdout):
        return None
    return name


def _chat_params(project: Project, name: str) -> dict[str, Any]:
    """The settings of a flow's terminal.chat node ({} without one)."""
    return next((step.params for step in project.flows[name].steps.values() if step.type == "terminal.chat"), {})


def _set_approvals(project: Project, name: str, value: str, said_to: TextIO) -> bool:
    """Take --approvals for this session, as /approvals in flow `name`'s chat would. False (and says why) when it can't."""
    from modulus.terminal.commands.settings_commands import set_at_start
    try:
        with contextlib.redirect_stdout(said_to):
            set_at_start(_chat_params(project, name), "approvals", value)
    except ValueError as e:
        print_error(e, said_to)
        return False
    return True


def _session_to_open(flow: str, folder: str, session_id: str | None, resume_session: bool | str | None,
                     carry_on: bool) -> str:
    """The conversation the chat opens, remembered as this folder's last one, for --continue."""
    if resume_session and session_id is None:
        if isinstance(resume_session, str) and resume_session not in ("", "pick"):
            matched = find_session(list_sessions(flow, folder), resume_session)
            session_id = matched["id"] if matched else resume_session
            record_session(flow, folder, session_id)
        else:
            session_id = pick_session(flow, folder)
    return session_id or session_for(flow, folder, carry_on)


def pick_session(deployment: str, workspace: str) -> str | None:
    """Let the user choose a recent session for this folder, or None when there aren't any."""
    entries = list_sessions(deployment, workspace)
    if not entries:
        return None
    if not sys.stdin.isatty():
        return entries[0]["id"]
    print(f"Recent {deployment} sessions in this folder:")
    shown = entries[:10]
    for i, e in enumerate(shown, 1):
        when = f"  ({e['updated']})" if e.get("updated") else ""
        snip = f"  {session_label(e)}" if session_label(e) else ""
        print(f"  {i}. {e['id']}{when}{snip}")
    while True:
        try:
            choice = input("Pick a session [1]: ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        chosen = None
        if not choice:
            chosen = shown[0]["id"]
        elif (entry := numbered(choice, shown)) is not None:
            chosen = entry["id"]
        else:
            chosen = next((e["id"] for e in entries if e["id"].startswith(choice)), None)
        if chosen is not None:
            record_session(deployment, workspace, chosen)
            return chosen
        print(f"No session matching {choice!r}. Enter 1-{len(shown)}, an id prefix, or press Enter for 1.")


# ----------------------------
# Starting
# ----------------------------

def _start(runner: Runner, project: Project, names: list[str], kept: dict[str, Any]) -> bool:
    """Start the flows, with the settings `kept` from before a /restart. False when none did."""
    settings.restore(kept.get("settings") or {})
    approvals_var = None
    if len(names) == 1 and settings.all_vars():
        from modulus.terminal.commands.settings_commands import declared_setting
        approvals_var = (declared_setting(_chat_params(project, names[0]), "approvals") or {}).get("var")
    runner.defer_sdks = True
    started = start_flows(runner, names, keep=approvals_var)
    # A flow started later (`modulus apply`) has no chat to wait for
    runner.defer_sdks = False
    if started and len(started) < len(names):
        print("Fix the problems above (in `modulus config`, or the files), then press Apply or run "
              "`modulus apply` to start the rest.")
    return bool(started)


def _announce(runner: Runner, open_browser: bool) -> None:
    """Say where the chat page is (and open it), how to update what's running, and what runs on a schedule."""
    chat_port = next((port for live in runner.lives.values() for port, nodes in running(live).ports().items()
                      if any(n.name in nodes for n in running(live).nodes_of("web"))), None)
    if chat_port is not None:
        chat_url = f"http://localhost:{chat_port}/"
        print(f"{Fore.GREEN}  chat: {chat_url}{Style.RESET_ALL}  (switch between flows at the top left)")
        if open_browser:
            webbrowser.open(chat_url)
    if runner.servers:
        print("[modulus] Edit and save the files, then press Apply in `modulus config` (or run "
              "`modulus apply`) to update them without restarting.")
    for name in runner.scheduled():
        nodes = running(runner.lives[name]).scheduled_nodes()
        print(f"{Fore.GREEN}  {name}: on a schedule ({', '.join(n.name for n in nodes)}){Style.RESET_ALL}")


# ----------------------------
# Starting again: /restart and /update
# ----------------------------

# What a full-screen chat may leave on, turned off before /restart or /update starts the new process: seen
# 2026-12-25, the terminal still had the kitty keyboard protocol on after /update, so it sent Enter as ESC [13u, which
# the new chat read as Escape and the text "[13u". Also mouse and focus reports, bracketed paste, in-band resize
# reports and the alternate screen; the new chat turns on what it uses
TERMINAL_RESET = ("\x1b[<99u"
                  "\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1015l\x1b[?1004l"
                  "\x1b[?2004l\x1b[?2048l\x1b[?1049l\x1b[?25h")


def reset_terminal(stream: Any = None) -> None:
    """Put the terminal back as a shell expects it before another program takes it over (see TERMINAL_RESET)."""
    stream = stream or sys.stdout
    try:
        if stream.isatty():
            stream.write(TERMINAL_RESET)
            stream.flush()
    except (OSError, ValueError):
        pass


def take_restart_settings() -> dict[str, Any]:
    """What the chat this one replaces left in RESTART_ENV ({} otherwise), taken out so commands run here don't get it."""
    try:
        saved = json.loads(os.environ.pop(RESTART_ENV, "") or "{}")
    except ValueError:
        return {}
    return saved if isinstance(saved, dict) else {}


def _restart(argv: list[str], keep: dict[str, Any], update_first: bool) -> None:
    """The same command in the folder it was started in, now on the installed Modulus, in place of this process."""
    if update_first:
        # /update: what `modulus update` does (the package, then the new version updates the home project's files)
        from modulus.cli.commands.update import update
        if not update():
            print("  The update didn't finish: starting again on the version that's installed")
    os.chdir(os.environ.get("MODULUS_CWD") or os.getcwd())
    os.environ[RESTART_ENV] = json.dumps(keep, default=str)
    reset_terminal()
    os.execv(argv[0], argv)
