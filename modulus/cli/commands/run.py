# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import signal
import socket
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

    def __init__(self, pull: bool = True):
        self.pull = pull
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
        project = load_project(".")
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
        live = LiveDeployment(name, Path("."), pull=apply_ollama_models if self.pull else None)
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


def run(deployment_name: Optional[str] = None, open_browser: bool = True, pull: bool = True,
        everything: bool = False, session_id: Optional[str] = None) -> bool:
    """
    Start a deployment (the named one, or one the user picks; with `everything`, all of them):
    pull the Ollama models its agents need, serve its api and web nodes, open the chat page, run
    its text nodes once, and chat in the terminal if it has a terminal node. With `everything`, a
    deployment with problems is skipped and the others start. Returns False if none started.

    They run in one process. Each serves its api and web nodes on its own port, and every port
    serves the same chat page (at /), which can talk to any of them. While they run, `modulus
    apply` and the editor's Apply button reload them from the files on disk (see modulus.core.live),
    and start deployments that aren't running yet.
    """
    if not Path(PROJECT_FILE).is_file():
        print(f"No {PROJECT_FILE} in this directory. Run `modulus init` first.")
        return False

    project = load_project(".")
    if not everything:
        chosen = choose_deployment(project, deployment_name, "run")
        if chosen is None:
            return False
        names = [chosen]
    else:
        names = list(project.deployments)
        for path, error in project.errors.items():
            if path.startswith("deployments/"):
                print(f"{Fore.RED}Skipping {path}: {error}{Style.RESET_ALL}")
        if not names:
            print(f"{Fore.RED}This project has no deployments to run. Add one to deployments/.{Style.RESET_ALL}")
            return False

    runner = Runner(pull)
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
