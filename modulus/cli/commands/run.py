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
from pathlib import Path
from typing import Any

from colorama import Fore, Style
from colorama import init as colorama_init

from modulus.cli.pick import choose_deployment
from modulus.core.live import LiveDeployment, ReloadError, remove_run_file, write_run_file
from modulus.core.models.deployment import SERVER_NODES
from modulus.core.project import PROJECT_FILE, load_project, relative_path
from modulus.core.resources.attachments import ImageError, load_image, with_images
from modulus.core.resources.runtime.fastapi_runtime import FastAPIServer
from modulus.core.sessions import (
    SESSIONS as SESSIONS,
)
from modulus.core.sessions import (
    _load_sessions as _load_sessions,
)
from modulus.core.sessions import (
    _normalize_entries as _normalize_entries,
)
from modulus.core.sessions import (
    _save_sessions as _save_sessions,
)
from modulus.core.sessions import (
    delete_session as delete_session,
)
from modulus.core.sessions import (
    find_session,
    list_sessions,
    record_session,
    session_for,
    session_label,
)
from modulus.core.sessions import (
    rename_session as rename_session,
)

colorama_init()


class Runner:
    """
    The deployments one `modulus run` serves. It can start more while it runs: `modulus apply` and
    the editor's Apply ask it to (POST /_modulus/start), for deployments that were added, or that
    couldn't start before, since `modulus run` began.
    """

    def __init__(self, pull: bool = True, profile: str | None = None):
        self.pull = pull
        self.profile = profile
        self.lives: dict[str, LiveDeployment] = {}   # every running deployment: the chat page's hub
        self.servers: list[tuple[str, FastAPIServer]] = []
        self.lock = threading.Lock()

    def ports(self) -> dict[int, str]:
        return {int(live.deployment.config.port): name for name, live in self.lives.items()
                if live.deployment.serves_http}

    def start(self, name: str, run_text: bool = False) -> dict[str, Any]:
        """
        Check, pull models for, and start one deployment (and with run_text, run its text nodes in
        the background). Returns {"ok", "deployment", "port", "problems"}; problems are printed too.
        """
        with self.lock:
            result = self._start(name)
        if not result["ok"]:
            print(f"{Fore.RED}Deployment {name} can't start:{Style.RESET_ALL}")
            for problem in result["problems"]:
                print(f"  {problem}")
            return result
        live = self.lives[name]
        for node in live.deployment.nodes_of("api"):
            print(f"{Fore.GREEN}  {name}: POST http://localhost:{result['port']}{node.path}{Style.RESET_ALL}  ({node.name})")
        if run_text:
            # Outside the lock, in the background: a text node takes as long as its flow does
            threading.Thread(target=live.deployment.run_text_nodes, daemon=True).start()
        return result

    def _start(self, name: str) -> dict[str, Any]:
        result = {"ok": False, "deployment": name, "port": None, "problems": []}
        if name in self.lives:
            result["problems"] = ["it's already running"]
            return result
        try:
            project = load_project(".", profile=self.profile)
        except ValueError as e:
            result["problems"] = [str(e)]
            return result
        if name not in project.deployments:
            error = project.errors.get(relative_path("deployment", name))
            result["problems"] = [error or f"there's no deployment called {name}"]
            return result
        config = project.deployments[name]
        problems = _problems(project, config, project.deployment_flows(config))
        if problems:
            result["problems"] = problems
            return result
        from modulus.core.nodes import load_node_types
        node_types = load_node_types(project.root)
        serves_http = any(
            n.type in SERVER_NODES
            or (n.type == "node" and (nt := node_types.get(n.node_type)) is not None and nt.kind == "source")
            for n in config.nodes.values()
        )
        port = config.port if serves_http else None
        if port is not None:
            other = self.ports().get(int(port))
            if other:
                result["problems"] = [f"port {port} is also used by deployment {other}; give it another port"]
                return result
            if _port_open(int(port)):
                result["problems"] = [f"port {port} is already in use (by another program, or another `modulus run`)"]
                return result

        # Imported here: apply imports this module's siblings
        from modulus.cli.commands.apply import apply_ollama_models
        if self.pull and not apply_ollama_models(project, project.flow_agents(project.deployment_flows(config))):
            result["problems"] = ["some Ollama models couldn't be pulled"]
            return result

        print(f"[modulus] Starting deployment: {name}")
        # Reloads pull models the changed agents need, unless --no-pull
        live = LiveDeployment(name, Path("."), pull=apply_ollama_models if self.pull else None, profile=self.profile)
        try:
            live.start()
        except ReloadError as e:
            result["problems"] = e.problems
            return result

        if live.deployment.serves_http:
            run_file = write_run_file(Path("."), name, int(port))
            # Every server shares the hub, so the chat page on any port reaches every deployment
            server = FastAPIServer(live, int(port), config.host, token=run_file["token"], hub=self.lives,
                                   starter=lambda other: self.start(other, run_text=True))
            try:
                server.start()
            except RuntimeError as e:
                remove_run_file(Path("."), name)
                result["problems"] = [str(e)]
                return result
            self.servers.append((name, server))
        else:
            live.deployment.start_sweeper()
        self.lives[name] = live
        result.update(ok=True, port=port)
        return result

    def wait(self) -> None:
        """Until Ctrl+C, or every server has stopped (servers started later count too)."""
        while any(server.thread.is_alive() for _, server in self.servers):
            time.sleep(0.5)

    def stop(self) -> None:
        for _, server in self.servers:
            server.stop()
        for live in self.lives.values():
            live.deployment.stop_sweeper()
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
        return sys.stdin.read()          # text held in memory (no file to wait on): all there already
    try:
        import select
        ready, _, _ = select.select([sys.stdin], [], [], wait)
    except (ValueError, OSError):
        return ""
    return sys.stdin.read() if ready else ""


def headless(name: str, prompt: str, session: str, output_format: str, max_cost: float | None,
             profile: str | None = None, images: list[str] | None = None) -> bool:
    """One request through a deployment without a chat: print the answer (or JSON), True when it worked."""
    # Only the answer goes to stdout, for scripts to read; anything printed on the way goes to stderr
    with contextlib.redirect_stdout(sys.stderr):
        try:
            deployment = LiveDeployment(name, Path("."), profile=profile).start()
        except (ReloadError, ValueError) as e:
            problems = getattr(e, "problems", None) or [str(e)]
            print(f"Deployment {name} can't start:\n" + "\n".join(f"  {p}" for p in problems), file=sys.stderr)
            return False
        node = next((n.name for n in deployment.nodes_of("terminal", "web", "api")), None)
        if node is None:
            print(f"Deployment {name} has no terminal, web or api node to send a request to", file=sys.stderr)
            return False
        event = deployment.new_event(node)
        event.max_cost = max_cost
        try:
            # Relative paths mean the folder the person ran modulus from, not the project's.
            start = Path(os.environ.get("MODULUS_CWD") or os.getcwd())
            attached = [load_image(start / Path(p).expanduser()) for p in images or []]
        except ImageError as e:
            print(str(e), file=sys.stderr)
            return False
        with with_images(attached):
            deployment.push(node, prompt, session, None, event)
    if output_format == "json":
        print(json.dumps({"response": event.response, "error": event.error, "cost": round(event.cost, 6),
                          "session_id": session, "run_id": event.id, "trace": event.trace}, default=str))
    elif event.error:
        print(event.error.get("message", "failed"), file=sys.stderr)
    else:
        print(event.response or "")
    return not event.error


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


def run(deployment_name: str | None = None, open_browser: bool = True, pull: bool = True,
        everything: bool = False, session_id: str | None = None, prompt: str | None = None,
        output_format: str = "text", max_cost: float | None = None, carry_on: bool = False,
        setup: bool = False, resume_session: bool | str | None = False, profile: str | None = None,
        images: list[str] | None = None) -> bool:
    """
    Start a deployment (the named one, or one the user picks; with `everything`, all of them):
    pull the Ollama models its agents need, serve its api and web nodes, open the chat page, run
    its text nodes once, and chat in the terminal if it has a terminal node. With `everything`, a
    deployment with problems is skipped and the others start. Returns False if none started.

    They run in one process. Each serves its api and web nodes on its own port, and every port
    serves the same chat page (at /), which can talk to any of them. While they run, `modulus
    apply` and the editor's Apply button reload them from the files on disk (see modulus.core.live),
    and start deployments that aren't running yet.

    With `prompt` (-p), it sends one request through the deployment instead, prints the answer (or
    JSON with `output_format`) and exits; text piped in is added to it. `carry_on` (--continue) carries
    on the last conversation with this deployment in the folder the command was started in. A project
    with a [setup] table asks its questions the first time (or with `setup`).
    """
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
    if prompt is not None or carry_on:
        name = deployment_name or (next(iter(project.deployments)) if len(project.deployments) == 1 else None)
        if name is None or name not in project.deployments:
            print("Name the deployment to send the request to" if name is None
                  else f"There's no deployment {name} (deployments/{name}.toml)", file=sys.stderr)
            return False
        session_id = session_id or session_for(name, os.environ.get("MODULUS_CWD", os.getcwd()), carry_on)
        if prompt is not None:
            piped = piped_input()
            if piped.strip():
                prompt = f"{prompt}\n\n## Input\n\n{piped}"
            return headless(name, prompt, session_id, output_format, max_cost, profile=profile, images=images)
        deployment_name = name
    if not everything:
        chosen = choose_deployment(project, deployment_name, "run")
        if chosen is None:
            return False
        names = [chosen]
        ws = os.environ.get("MODULUS_CWD", os.getcwd())
        if resume_session and session_id is None:
            if isinstance(resume_session, str) and resume_session not in ("", "pick"):
                matched = find_session(list_sessions(chosen, ws), resume_session)
                session_id = matched["id"] if matched else resume_session
                record_session(chosen, ws, session_id)
            else:
                session_id = pick_session(chosen, ws)
        # Remembered as this folder's last conversation, for --continue
        session_id = session_id or session_for(chosen, ws, False)
    else:
        names = list(project.deployments)
        for path, error in project.errors.items():
            if path.startswith("deployments/"):
                print(f"{Fore.RED}Skipping {path}: {error}{Style.RESET_ALL}")
        if not names:
            print(f"{Fore.RED}This project has no deployments to run. Add one to deployments/.{Style.RESET_ALL}")
            return False

    runner = Runner(pull, profile=profile)
    started = [name for name in names if runner.start(name)["ok"]]
    if not started:
        return False
    if len(started) < len(names):
        print("Fix the problems above (in `modulus config`, or the files), then press Apply or run "
              "`modulus apply` to start the rest.")

    chat = next((live for live in runner.lives.values() if live.deployment.nodes_of("web")), None)
    if chat is not None:
        chat_url = f"http://localhost:{chat.deployment.config.port}/"
        print(f"{Fore.GREEN}  chat: {chat_url}{Style.RESET_ALL}  (switch between deployments at the top left)")
        if open_browser:
            webbrowser.open(chat_url)
    if runner.servers:
        print("[modulus] Edit and save the files, then press Apply in `modulus config` (or run "
              "`modulus apply`) to update them without restarting.")

    for name in started:
        runner.lives[name].deployment.run_text_nodes()

    # A terminal node: chat here, while any api and web nodes are served in the background
    terminals = [(name, node.name) for name in started for node in runner.lives[name].deployment.nodes_of("terminal")]
    if not runner.servers and not terminals:
        return True

    # Treat `kill` like Ctrl+C so the servers shut down cleanly
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)

    try:
        if terminals:
            from modulus.core.resources.runtime.terminal import TerminalChat
            name, node = terminals[0]
            if len(terminals) > 1:
                print(f"{Fore.YELLOW}Several deployments have a terminal node; chatting with {name}.{Style.RESET_ALL}")
            TerminalChat(runner.lives[name], node, session_id=session_id).run()
        else:
            runner.wait()
    except KeyboardInterrupt:
        print("Shutting down...")
    finally:
        runner.stop()
    return True


def _port_open(port: int) -> bool:
    """Something already answers on this port (binding 0.0.0.0 can succeed even when 127.0.0.1 is taken)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def _problems(project, config, flow_names) -> list[str]:
    """`modulus verify`, limited to the files this deployment uses."""
    # Imported here: verify imports the CLI's other commands' modules
    from modulus.cli.commands.verify import verify_project

    used = {relative_path("deployment", config.name)}
    used |= {relative_path("flow", name) for name in flow_names}
    used |= {relative_path("agent", name) for name in project.flow_agents(flow_names)}
    return [p for p in verify_project(project) if p.split(": ", 1)[0] in used]
