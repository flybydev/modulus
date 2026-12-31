# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextlib
import json
import os
import signal
import socket
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from colorama import Fore, Style
from colorama import init as colorama_init

from modulus.cli.pick import choose_flow, runnable_flows
from modulus.core import settings
from modulus.core.project import CHAT_TRIGGERS, PROJECT_FILE, home, load_project, relative_path
from modulus.core.resources.attachments import ImageError, load_image, with_images
from modulus.core.serving.deployment import Deployment
from modulus.core.serving.live import (
    LiveDeployment,
    LoadedProject,
    ReloadError,
    remove_run_file,
    runnable,
    used_files,
    write_run_file,
)
from modulus.core.sessions.store import (
    SESSIONS as SESSIONS,
)
from modulus.core.sessions.store import (
    _load_sessions as _load_sessions,
)
from modulus.core.sessions.store import (
    _normalize_entries as _normalize_entries,
)
from modulus.core.sessions.store import (
    _save_sessions as _save_sessions,
)
from modulus.core.sessions.store import (
    address_of,
    find_session,
    list_sessions,
    record_session,
    saved_session,
    session_for,
    session_label,
)
from modulus.core.sessions.store import (
    delete_session as delete_session,
)
from modulus.core.sessions.store import (
    rename_session as rename_session,
)

if TYPE_CHECKING:
    from modulus.core.serving.fastapi_runtime import FastAPIServer

colorama_init()

# What a chat's /restart leaves for the chat it starts (TerminalChat.session_settings, as JSON). In the environment
# rather than the command line, which other users can see: a /set value may be a key
RESTART_ENV = "MODULUS_RESTART_SETTINGS"


def _running(live: LiveDeployment) -> Deployment:
    """The deployment of a flow the Runner started: start() builds it before the flow joins `lives`."""
    assert live.deployment is not None
    return live.deployment


class Runner:
    """
    The flows one `modulus run` serves. It can start more while it runs: `modulus apply` and
    the editor's Apply ask it to (POST /_modulus/start), for flows that were added, or that
    couldn't start before, since `modulus run` began.
    """

    def __init__(self, pull: bool = True, profile: str | None = None):
        self.pull = pull
        self.profile = profile
        # Leave the SDKs of a flow with a terminal chat for once the chat is up (load_sdks_once_up)
        self.defer_sdks = False
        self.lives: dict[str, LiveDeployment] = {}   # every running deployment: the chat page's hub
        self.servers: list[tuple[str, FastAPIServer]] = []
        self.lock = threading.Lock()

    def ports(self) -> dict[int, str]:
        return {port: name for name, live in self.lives.items() for port in _running(live).ports()}

    def start(self, name: str) -> dict[str, Any]:
        """
        Check, pull models for, and start one flow's triggers. Returns {"ok", "deployment", "port",
        "problems"} ("deployment" is the flow's name); problems are printed too.
        """
        with self.lock:
            result = self._start(name)
        if not result["ok"]:
            print(f"{Fore.RED}Flow {name} can't start:{Style.RESET_ALL}")
            for problem in result["problems"]:
                print(f"  {problem}")
            return result
        live = self.lives[name]
        for node in _running(live).nodes_of("api"):
            port = next((p for p, nodes in live.ports().items() if node.name in nodes), result["port"])
            print(f"{Fore.GREEN}  {name}: POST http://localhost:{port}{node.path}{Style.RESET_ALL}  ({node.name})")
        return result

    def _start(self, name: str) -> dict[str, Any]:
        result = {"ok": False, "deployment": name, "port": None, "problems": []}
        if name in self.lives:
            result["problems"] = ["it's already running"]
            return result
        try:
            # With the settings changed before a /restart: checked, and their models pulled, like the files' own
            loaded = LoadedProject(Path("."), self.profile)
        except ValueError as e:
            result["problems"] = [str(e)]
            return result
        project = loaded.project
        if name not in project.flows:
            error = project.errors.get(relative_path("flow", name))
            result["problems"] = [error or f"there's no flow called {name}"]
            return result
        try:
            config = runnable(project, name)
        except ValueError as e:
            result["problems"] = [str(e)]
            return result
        loaded.watch(used_files(project, config))
        problems = _problems(project, config, project.deployment_flows(config))
        if problems:
            result["problems"] = problems
            return result
        from modulus.core.nodes import _resolve
        wanted = sorted({int(_resolve(v, project.vars.values)) for v in config.params.get("ports", {}).values()})
        for port in wanted:
            other = self.ports().get(port)
            if other:
                result["problems"] = [f"port {port} is also used by {other}; give it another port"]
                return result
            if _port_open(port):
                result["problems"] = [f"port {port} is already in use (by another program, or another `modulus run`)"]
                return result

        # Imported here: apply imports this module's siblings
        from modulus.cli.commands.apply import apply_ollama_models
        if self.pull and not apply_ollama_models(project, project.flow_agents(project.deployment_flows(config))):
            result["problems"] = ["some Ollama models couldn't be pulled"]
            return result

        print(f"[modulus] Starting flow: {name}")
        # Reloads pull models the changed agents need, unless --no-pull
        live = LiveDeployment(name, Path("."), pull=apply_ollama_models if self.pull else None, profile=self.profile,
                              defer_sdks=self.defer_sdks and any(n.type == "terminal" for n in config.nodes.values()))
        try:
            live.start(verified=loaded)
        except ReloadError as e:
            result["problems"] = e.problems
            return result

        if wanted:
            # Imported here: a terminal chat serves nothing over HTTP, and starts faster without the web stack
            from modulus.core.serving.fastapi_runtime import FastAPIServer
            run_file = write_run_file(Path("."), name, wanted[0])
            for port in wanted:
                # Every server shares the hub, so the chat page on any port reaches every deployment
                server = FastAPIServer(live, port, config.host, token=run_file["token"], hub=self.lives,
                                       starter=lambda other: self.start(other), per_port=True)
                try:
                    server.start()
                except RuntimeError as e:
                    for started_name, started in [x for x in self.servers if x[0] == name]:
                        started.stop()
                    self.servers = [x for x in self.servers if x[0] != name]
                    remove_run_file(Path("."), name)
                    result["problems"] = [f"port {port}: {e}"]
                    return result
                self.servers.append((name, server))
                print(f"{Fore.GREEN}  {name}: port {port} serves {', '.join(live.ports().get(port, []))}"
                      f"{Style.RESET_ALL}")
        else:
            _running(live).start_sweeper()
        self.lives[name] = live
        result.update(ok=True, port=wanted[0] if wanted else None)
        return result

    def scheduled(self) -> list[str]:
        """Flows with schedules: they run on their own, so `modulus run` stays up for them."""
        return [name for name, live in self.lives.items() if _running(live).scheduled_nodes()]

    def wait(self, reload_every: float = 5.0) -> None:
        """Until Ctrl+C, or every server has stopped and no flow has schedules (servers started later count too)."""
        served = {name for name, _ in self.servers}
        last = time.monotonic()
        said: dict[str, list[str]] = {}
        while any(server.thread.is_alive() for _, server in self.servers) or self.scheduled():
            time.sleep(0.5)
            if time.monotonic() - last < reload_every:
                continue
            last = time.monotonic()
            # A flow no server serves can't be reached by `modulus apply`, so it picks up edited files here
            for name, live in list(self.lives.items()):
                if name not in served:
                    result = live.reload()
                    problems = [] if result.get("ok") else list(result.get("problems", []))
                    # Said once, not every few seconds until it's fixed
                    for problem in problems if problems != said.get(name) else []:
                        print(f"{Fore.YELLOW}[modulus] {name} keeps running its previous version: "
                              f"{problem}{Style.RESET_ALL}")
                    said[name] = problems

    def stop(self) -> None:
        for _, server in self.servers:
            server.stop()
        for live in self.lives.values():
            _running(live).stop_sweeper()
        for name, _ in self.servers:
            remove_run_file(Path("."), name)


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
        elif choice.isdigit() and 1 <= int(choice) <= len(shown):
            chosen = shown[int(choice) - 1]["id"]
        else:
            for e in entries:
                if e["id"].startswith(choice):
                    chosen = e["id"]
                    break
        if chosen is not None:
            record_session(deployment, workspace, chosen)
            return chosen
        print(f"No session matching {choice!r}. Enter 1-{len(shown)}, an id prefix, or press Enter for 1.")


def piped_input(wait: float = 0.5) -> str:
    """
    Text piped in (`git diff | modulus run reviewer -p ...`), or "" when there's none. Standard input that isn't
    a terminal isn't always a pipe with something in it (cron, CI, a parent process holding it open), so
    it's only read when something arrives within `wait` seconds or it's already at its end.
    """
    if sys.stdin is None or sys.stdin.closed or sys.stdin.isatty():
        return ""
    try:
        sys.stdin.fileno()
    except (OSError, ValueError, AttributeError):
        try:
            return sys.stdin.read()      # text held in memory (no file to wait on): all there already
        except OSError:
            return ""                    # standard input that can't be read has nothing piped in
    try:
        import select
        ready, _, _ = select.select([sys.stdin], [], [], wait)
    except (ValueError, OSError):
        return ""
    return sys.stdin.read() if ready else ""


def headless_flow(name: str, prompt: str, session: str, output_format: str, max_cost: float | None,
                  profile: str | None = None, images: list[str] | None = None) -> bool:
    """
    One request through a flow without its chats: it comes in through the flow's first chat trigger
    (or its first trigger), reply nodes pass what reaches them on instead of sending it, and that
    answer (or, with no reply reached, the flow's own answer) is printed, or JSON. The run is
    recorded like any other, so `modulus resume` can carry it on. A flow without triggers answers
    the request directly. True when it worked.
    """
    from modulus.core.approvals.scope import with_scope
    from modulus.core.reply import without_replies
    from modulus.core.sessions.bus import agent_session

    asked = prompt
    prompt, scope = _headless_scope(asked)
    # What an agent's command sends isn't the person's word
    said = [] if agent_session() else [prompt]
    if asked and not prompt:
        return False    # only a @scope, which was refused
    try:
        with contextlib.redirect_stdout(sys.stderr):
            project = load_project(".", profile=profile)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return False
    triggers = project.flow_triggers(name)
    if not triggers:
        with with_scope(scope, said), _agents_from_here(session):
            return _headless_without_triggers(project, name, prompt, session, output_format, max_cost, images)
    with contextlib.redirect_stdout(sys.stderr):
        try:
            deployment = LiveDeployment(name, Path("."), profile=profile).start()
        except (ReloadError, ValueError) as e:
            problems = getattr(e, "problems", None) or [str(e)]
            print(f"Flow {name} can't run:\n" + "\n".join(f"  {p}" for p in problems), file=sys.stderr)
            return False
        flow = project.flows[name]
        origin = next((t for t in triggers if flow.steps[t].type in CHAT_TRIGGERS), triggers[0])
        event = deployment.new_event(origin)
        event.max_cost = max_cost
        try:
            start = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
            attached = [load_image(start / Path(p).expanduser()) for p in images or []]
        except ImageError as e:
            print(str(e), file=sys.stderr)
            return False
        with with_images(attached), without_replies(), with_scope(scope, said), _agents_from_here(session):
            deployment.push(origin, prompt, session, None, event)
    answer = event.response if event.responded else event.output
    if output_format == "json":
        print(json.dumps({"response": answer, "error": event.error, "cost": round(event.cost, 6),
                          "session_id": session, "run_id": event.id, "trace": event.trace}, default=str))
    elif event.error:
        print(event.error.get("message", "failed"), file=sys.stderr)
    else:
        print(answer or "")
    return not event.error


def _headless_scope(prompt: str) -> tuple[str, Any]:
    """A -p request without its @scope, and the scope: none when an agent's command sends it (see core/approvals/scope.py)."""
    from modulus.core.approvals.scope import split, take
    from modulus.core.sessions.bus import agent_session

    named, rest = split(prompt)
    if named and agent_session():
        print("@scope isn't granted: an agent sent this request, and only the person can give it", file=sys.stderr)
        return rest, None
    prompt, scope, problems = take(prompt, Path(os.environ.get("MODULUS_CWD") or os.getcwd()))
    for problem in problems:
        print(f"@scope: not granted: {problem}", file=sys.stderr)
    return prompt, scope


@contextlib.contextmanager
def _agents_from_here(session: str):
    """
    Mark what this process sends or starts as an agent's (agent_session): a -p request has no chat that would, and
    its agent's `modulus send` isn't the person's. One an agent started itself keeps that agent's session.
    """
    from modulus.core.sessions.bus import SESSION_ENV

    if os.environ.get(SESSION_ENV):
        yield
        return
    os.environ[SESSION_ENV] = session
    try:
        yield
    finally:
        os.environ.pop(SESSION_ENV, None)


def _headless_without_triggers(project, name: str, prompt: str, session: str, output_format: str,
                               max_cost: float | None, images: list[str] | None) -> bool:
    """One request straight into a flow that has no triggers (headless_flow)."""
    from modulus.core.build import build_flows
    from modulus.core.resources.flow import FlowError
    from modulus.core.serving.live import flow_files
    from modulus.core.verify import verify_project

    with contextlib.redirect_stdout(sys.stderr):
        used = {relative_path("flow", n) for n in project.with_subflows([name])}
        used |= {relative_path("agent", a) for a in project.flow_agents([name])}
        used |= {file for file in flow_files(project, name) if file.endswith(".py")}     # its node types' code
        problems = [p for p in verify_project(project) if p.split(": ", 1)[0] in used]
        if problems:
            print(f"Flow {name} can't run:\n" + "\n".join(f"  {p}" for p in problems), file=sys.stderr)
            return False
        try:
            flows, _, _ = build_flows(project, [name])
            start = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
            attached = [load_image(start / Path(p).expanduser()) for p in images or []]
        except (ValueError, ImageError) as e:
            print(str(e), file=sys.stderr)
            return False
        flow = flows[name]
        error, output, trace = None, None, []
        with with_images(attached):
            try:
                result = flow.run(prompt, session_id=session, max_cost=max_cost)
                output, trace = result.output, result.trace
            except FlowError as e:
                error, trace = {"message": str(e), "flow": e.flow, "step": e.step}, e.trace
        spent = getattr(flow, "last_budget", None)
        cost = spent.spent if spent is not None else 0.0
    if output_format == "json":
        print(json.dumps({"response": output, "error": error, "cost": round(cost, 6), "session_id": session,
                          "trace": trace}, default=str))
    elif error:
        print(error["message"], file=sys.stderr)
    else:
        print(output or "")
    return error is None


def setup_if_needed(setup: bool, interactive: bool) -> bool:
    """Ask the project's [setup] questions the first time (or when asked to again). False: they can't be asked."""
    from modulus.cli.setup import needs_setup, run_setup, setup_config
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


def _chat_params(project: Any, name: str) -> dict[str, Any]:
    """The settings of a flow's terminal.chat node ({} without one)."""
    return next((step.params for step in project.flows[name].steps.values() if step.type == "terminal.chat"), {})


def _set_approvals(project: Any, name: str, value: str) -> bool:
    """Take --approvals for this session, as /approvals in flow `name`'s chat would. False (and says why) when it can't."""
    from modulus.terminal.commands.settings_commands import set_at_start
    try:
        set_at_start(_chat_params(project, name), "approvals", value)
    except ValueError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}")
        return False
    return True


def start_flows(runner: Any, names: list[str], keep: str | None = None) -> list[str]:
    """
    Start the flows, and return those that did. When none does with the settings kept from before a /restart (one
    may not suit the new version), they are dropped and the flows start with the files' own. The [vars] name `keep`
    stays: it says how actions are approved, which mustn't become looser than the person chose.
    """
    changed = bool(settings.all_vars().keys() - {keep} or settings.all_agent_params())
    try:
        started = [name for name in names if runner.start(name)["ok"]]
    except Exception as e:
        if not changed:
            raise
        print(f"  {type(e).__name__}: {e}")
        started = []
    if started or not changed:
        return started
    print(f"{Fore.YELLOW}Trying again without the settings changed in the chat before it restarted{Style.RESET_ALL}")
    kept = settings.var(keep) if keep else None
    settings.clear()
    if keep:
        settings.set_var(keep, kept)
    return [name for name in names if runner.start(name)["ok"]]


def load_sdks_once_up(chat: Any, lives: list[LiveDeployment], closed: threading.Event) -> None:
    """Import the SDKs the flows left for later, once `chat` has drawn its prompt: before, they'd hold it up."""
    def load() -> None:
        for live in lives:
            live.load_sdks()

    def wait() -> None:
        while not closed.wait(0.01):
            app = getattr(chat, "_textual_app", None)
            if app is not None and app.call_after_refresh(load):
                return
            if getattr(chat, "_piped", False):
                return load()

    threading.Thread(target=wait, name="modulus-sdks-wait", daemon=True).start()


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
    if approvals is not None and everything:
        print(f"{Fore.RED}--approvals is for one flow's session: name the flow instead of --all{Style.RESET_ALL}")
        return False
    if reports_to is not None:
        from modulus.core.sessions.bus import find_live_session
        coordinator, problem = (find_live_session(reports_to) if reports_to.strip()
                                else (None, "Give the session's id."))
        if coordinator is None:
            print(f"{Fore.RED}--reports-to: {problem}{Style.RESET_ALL}",
                  file=sys.stderr if prompt is not None else sys.stdout)
            return False
        reports_to = str(coordinator["session_id"])
    if chat_name is not None:
        from modulus.core.sessions.addresses import name_problem
        if problem := name_problem(chat_name):
            print(f"{Fore.RED}--name: {problem}{Style.RESET_ALL}", file=sys.stderr if prompt is not None else sys.stdout)
            return False
    if not Path(PROJECT_FILE).is_file():
        print(f"No {PROJECT_FILE} in this directory. Run `modulus example <folder>` to create a project.")
        return False
    with contextlib.redirect_stdout(sys.stderr) if prompt is not None else contextlib.nullcontext():
        if not setup_if_needed(setup, interactive=prompt is None):
            return False

    try:
        project = load_project(".", profile=profile)
    except ValueError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}", file=sys.stderr if prompt is not None else sys.stdout)
        return False
    ws = os.environ.get("MODULUS_CWD", os.getcwd())
    if deployment_name is None and (prompt is not None or carry_on) and not everything:
        names = runnable_flows(project)
        deployment_name = names[0] if len(names) == 1 else None
        if deployment_name is None:
            print("Name the flow to send the request to: modulus run <flow> -p \"...\"", file=sys.stderr)
            return False
    if prompt is not None:
        if deployment_name is None:
            print("Name the flow to send the request to: modulus run <flow> -p \"...\"", file=sys.stderr)
            return False
        if deployment_name not in project.flows:
            error = project.errors.get(relative_path("flow", deployment_name))
            print(error or f"There's no flow {deployment_name} (flows/{deployment_name}.toml)", file=sys.stderr)
            return False
        with contextlib.redirect_stdout(sys.stderr):
            if approvals is not None and not _set_approvals(project, deployment_name, approvals):
                return False
        session_id = session_id or session_for(deployment_name, ws, carry_on)
        piped = piped_input()
        if piped.strip():
            # Named as what the request is about, so "this" in the request reads as the piped text
            prompt = f"{prompt}\n\n## Input piped to this request (what it refers to)\n\n{piped}"
        return headless_flow(deployment_name, prompt, session_id, output_format, max_cost, profile=profile, images=images)
    if not everything:
        chosen = choose_flow(project, deployment_name, "run")
        if chosen is None:
            return False
        if not project.flow_triggers(chosen):
            print(f"{Fore.RED}Flow {chosen} has no triggers, so there's nothing to serve: add a trigger node, "
                  f"or send it one request with -p{Style.RESET_ALL}")
            return False
        if approvals is not None and not _set_approvals(project, chosen, approvals):
            return False
        names = [chosen]
        if resume_session and session_id is None:
            if isinstance(resume_session, str) and resume_session not in ("", "pick"):
                matched = find_session(list_sessions(chosen, ws), resume_session)
                session_id = matched["id"] if matched else resume_session
                record_session(chosen, ws, session_id)
            else:
                session_id = pick_session(chosen, ws)
        # Remembered as this folder's last conversation, for --continue
        session_id = session_id or session_for(chosen, ws, carry_on)
        if reports_to is not None:
            from modulus.core.sessions.reports import circle
            if why := circle(address_of(saved_session(chosen, ws, session_id)) or session_id, reports_to):
                print(f"{Fore.RED}--reports-to: {why}. It's the conversation being carried on.{Style.RESET_ALL}")
                return False
    else:
        names = runnable_flows(project)
        for path, error in project.errors.items():
            if path.startswith("flows/"):
                print(f"{Fore.RED}Skipping {path}: {error}{Style.RESET_ALL}")
        if not names:
            print(f"{Fore.RED}This project has no flows with triggers to run.{Style.RESET_ALL}")
            return False

    runner = Runner(pull, profile=profile)
    settings.restore(kept.get("settings") or {})
    approvals_var = None
    if len(names) == 1 and settings.all_vars():
        from modulus.terminal.commands.settings_commands import declared_setting
        approvals_var = (declared_setting(_chat_params(project, names[0]), "approvals") or {}).get("var")
    runner.defer_sdks = True
    started = start_flows(runner, names, keep=approvals_var)
    # A flow started later (`modulus apply`) has no chat to wait for
    runner.defer_sdks = False
    if not started:
        return False
    if len(started) < len(names):
        print("Fix the problems above (in `modulus config`, or the files), then press Apply or run "
              "`modulus apply` to start the rest.")

    chat_port = next((port for live in runner.lives.values() for port, nodes in _running(live).ports().items()
                      if any(n.name in nodes for n in _running(live).nodes_of("web"))), None)
    if chat_port is not None:
        chat_url = f"http://localhost:{chat_port}/"
        print(f"{Fore.GREEN}  chat: {chat_url}{Style.RESET_ALL}  (switch between flows at the top left)")
        if open_browser:
            webbrowser.open(chat_url)
    if runner.servers:
        print("[modulus] Edit and save the files, then press Apply in `modulus config` (or run "
              "`modulus apply`) to update them without restarting.")

    # A terminal node: chat here, while any api and web nodes are served in the background
    terminals = [(name, node.name) for name in started for node in _running(runner.lives[name]).nodes_of("terminal")]
    for name in runner.scheduled():
        nodes = _running(runner.lives[name]).scheduled_nodes()
        print(f"{Fore.GREEN}  {name}: on a schedule ({', '.join(n.name for n in nodes)}){Style.RESET_ALL}")
    if not runner.servers and not terminals and not runner.scheduled():
        return True

    # Treat `kill` like Ctrl+C so the servers shut down cleanly
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)

    restart: list[str] | None = None
    update_first = False
    keep: dict[str, Any] = {}
    try:
        if terminals:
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
            restart = chat.restart_argv
            keep = chat.session_settings()
            update_first = chat.update_first
        else:
            runner.wait()
    except KeyboardInterrupt:
        print("Shutting down...")
    finally:
        runner.stop()
    if restart and update_first:
        # /update: what `modulus update` does (the package, then the new version updates the home project's files)
        from modulus.cli.commands.update import update
        if not update():
            print("  The update didn't finish: starting again on the version that's installed")
    if restart:
        # /restart and /update: the same command in the folder it was started in, now on the installed Modulus
        os.chdir(os.environ.get("MODULUS_CWD") or os.getcwd())
        os.environ[RESTART_ENV] = json.dumps(keep, default=str)
        reset_terminal()
        os.execv(restart[0], restart)
    return True


def _port_open(port: int) -> bool:
    """Something already answers on this port (binding 0.0.0.0 can succeed even when 127.0.0.1 is taken)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def _problems(project, config, flow_names) -> list[str]:
    """`modulus verify`, limited to the files this flow uses."""
    # Imported here: verify imports the CLI's other commands' modules
    from modulus.cli.commands.verify import verify_project
    from modulus.core.serving.live import used_files
    from modulus.core.verify import is_advisory

    used = set(used_files(project, config))
    used |= {relative_path("agent", name) for name in project.flow_agents(flow_names)}
    found = verify_project(project)
    # Advice (a model with no price) is said once and doesn't stop the flow
    for problem in found:
        if is_advisory(problem) and any(file in problem for file in used):
            print(f"[modulus] warning: {problem}")
    return [p for p in found if not is_advisory(p) and p.split(": ", 1)[0] in used]
