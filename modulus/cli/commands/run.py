# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import contextlib
import json
import os
import secrets
import signal
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from colorama import Fore, Style, init as colorama_init

from modulus.cli.pick import choose_deployment
from modulus.core.live import LiveDeployment, ReloadError, remove_run_file, write_run_file
from modulus.core.models.deployment import SERVER_NODES
from modulus.core.project import PROJECT_FILE, load_project, relative_path
from modulus.core.resources.runtime.fastapi_runtime import FastAPIServer

colorama_init()


class Runner:
    """
    The deployments one `modulus run` serves. It can start more while it runs: `modulus apply` and
    the editor's Apply ask it to (POST /_modulus/start), for deployments that were added, or that
    couldn't start before, since `modulus run` began.
    """

    def __init__(self, pull: bool = True, profile: Optional[str] = None):
        self.pull = pull
        self.profile = profile
        self.lives: Dict[str, LiveDeployment] = {}   # every running deployment: the chat page's hub
        self.servers: List[Tuple[str, FastAPIServer]] = []
        self.lock = threading.Lock()

    def ports(self) -> Dict[int, str]:
        return {int(live.deployment.config.port): name for name, live in self.lives.items()
                if live.deployment.serves_http}

    def start(self, name: str, run_text: bool = False) -> Dict[str, Any]:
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

    def _start(self, name: str) -> Dict[str, Any]:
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
        port = config.port if any(n.type in SERVER_NODES for n in config.nodes.values()) else None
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
        for name, _ in self.servers:
            remove_run_file(Path("."), name)


# The last conversation of each deployment in each folder, for --continue
SESSIONS = Path(".modulus") / "sessions"


def _load_sessions(deployment: str) -> dict:
    path = SESSIONS / f"{deployment}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _normalize_entries(raw) -> list:
    if isinstance(raw, str):
        return [{"id": raw, "updated": ""}]
    if isinstance(raw, list):
        return [e if isinstance(e, dict) else {"id": str(e), "updated": ""} for e in raw if e]
    return []


def list_sessions(deployment: str, workspace: str) -> list:
    """Recent sessions for `deployment` in `workspace`, newest first."""
    return _normalize_entries(_load_sessions(deployment).get(workspace))


def record_session(deployment: str, workspace: str, session_id: str, snippet: Optional[str] = None) -> None:
    """Remember `session_id` as the most recent session for `deployment` in `workspace`."""
    from datetime import datetime, timezone
    path = SESSIONS / f"{deployment}.json"
    sessions = _load_sessions(deployment)
    entries = _normalize_entries(sessions.get(workspace))
    existing = next((e for e in entries if e.get("id") == session_id), None)
    clean_snippet = " ".join(snippet.split())[:60] if snippet else ""
    saved_snippet = (existing.get("snippet") if existing else "") or clean_snippet
    entry = {"id": session_id, "updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")}
    if saved_snippet:
        entry["snippet"] = saved_snippet
    if existing and existing.get("name"):
        entry["name"] = existing["name"]
    entries = [entry] + [e for e in entries if e.get("id") != session_id]
    sessions[workspace] = entries[:20]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sessions, indent=1), encoding="utf-8")


def session_label(entry: dict) -> str:
    """What to show for a session: the name it was given, else the start of its first message."""
    return entry.get("name") or entry.get("snippet") or ""


def find_session(entries: list, wanted: str) -> Optional[dict]:
    """A session by its number in `entries`, or by its id or the start of it."""
    if wanted.isdigit() and 1 <= int(wanted) <= len(entries) and len(wanted) < 4:
        return entries[int(wanted) - 1]
    return next((e for e in entries if e["id"].startswith(wanted)), None)


def _save_sessions(deployment: str, sessions: dict) -> None:
    path = SESSIONS / f"{deployment}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sessions, indent=1), encoding="utf-8")


def rename_session(deployment: str, workspace: str, session_id: str, name: str) -> bool:
    """Give a session a name (an empty one takes the name off). False when the session isn't remembered."""
    sessions = _load_sessions(deployment)
    entries = _normalize_entries(sessions.get(workspace))
    entry = next((e for e in entries if e.get("id") == session_id), None)
    if entry is None:
        return False
    name = " ".join(name.split())[:60]
    if name:
        entry["name"] = name
    else:
        entry.pop("name", None)
    sessions[workspace] = entries
    _save_sessions(deployment, sessions)
    return True


def delete_session(deployment: str, workspace: str, session_id: str) -> bool:
    """Forget a session in the list (its conversation memory is the caller's to clear). False when it isn't there."""
    sessions = _load_sessions(deployment)
    entries = _normalize_entries(sessions.get(workspace))
    kept = [e for e in entries if e.get("id") != session_id]
    if len(kept) == len(entries):
        return False
    sessions[workspace] = kept
    _save_sessions(deployment, sessions)
    return True


def session_for(deployment: str, workspace: str, carry_on: bool) -> str:
    """This folder's last conversation with the deployment (to carry on), or a new one, remembered as its last."""
    entries = list_sessions(deployment, workspace)
    session = entries[0]["id"] if (carry_on and entries) else None
    if session is None:
        session = secrets.token_hex(6)
        record_session(deployment, workspace, session)
    return session


def pick_session(deployment: str, workspace: str) -> Optional[str]:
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


def headless(name: str, prompt: str, session: str, output_format: str, max_cost: Optional[float],
             profile: Optional[str] = None) -> bool:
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


def run(deployment_name: Optional[str] = None, open_browser: bool = True, pull: bool = True,
        everything: bool = False, session_id: Optional[str] = None, prompt: Optional[str] = None,
        output_format: str = "text", max_cost: Optional[float] = None, carry_on: bool = False,
        setup: bool = False, resume_session: bool | str | None = False, profile: Optional[str] = None) -> bool:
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
        print(f"No {PROJECT_FILE} in this directory. Run `modulus init` first.")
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
            return headless(name, prompt, session_id, output_format, max_cost, profile=profile)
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


def _problems(project, config, flow_names) -> List[str]:
    """`modulus verify`, limited to the files this deployment uses."""
    # Imported here: verify imports the CLI's other commands' modules
    from modulus.cli.commands.verify import verify_project

    used = {relative_path("deployment", config.name)}
    used |= {relative_path("flow", name) for name in flow_names}
    used |= {relative_path("agent", name) for name in project.flow_agents(flow_names)}
    return [p for p in verify_project(project) if p.split(": ", 1)[0] in used]
