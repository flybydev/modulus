# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import signal
import socket
import webbrowser
from pathlib import Path
from typing import Optional

from colorama import Fore, Style, init as colorama_init

from modulus.core.live import LiveDeployment, ReloadError, remove_run_file, write_run_file
from modulus.core.project import PROJECT_FILE, load_project, relative_path
from modulus.core.resources.runtime.fastapi_runtime import FastAPIServer

colorama_init()


def run(deployment_name: Optional[str] = None, open_browser: bool = True, pull: bool = True) -> bool:
    """
    Start every deployment (or just the named one): pull the Ollama models their agents need,
    serve their api and chat nodes, open the chat page, and run their text nodes once. A
    deployment with problems is skipped and the others start. Returns False if none started.

    They run in one process. Each serves its api and chat nodes on its own port, and every port
    serves the same chat page (at /), which can talk to any of them. While they run, `modulus
    apply` and the editor's Apply button reload them from the files on disk (see modulus.core.live).
    """
    if not Path(PROJECT_FILE).is_file():
        print(f"No {PROJECT_FILE} in this directory. Run `modulus init` first.")
        return False

    project = load_project(".")
    if deployment_name is not None:
        try:
            names = [project.deployment(deployment_name).name]
        except ValueError as e:
            print(f"{Fore.RED}{e}{Style.RESET_ALL}")
            return False
    else:
        names = list(project.deployments)
        for path, error in project.errors.items():
            if path.startswith("deployments/"):
                print(f"{Fore.RED}Skipping {path}: {error}{Style.RESET_ALL}")
        if not names:
            print(f"{Fore.RED}This project has no deployments to run. Add one to deployments/.{Style.RESET_ALL}")
            return False

    # Check each one; a broken deployment doesn't stop the others
    ready, ports = [], {}
    for name in names:
        config = project.deployments[name]
        if not _check(project, config, project.deployment_flows(config)):
            continue
        port = config.port if any(n.type in ("api", "chat") for n in config.nodes.values()) else None
        if port is not None:
            if port in ports:
                print(f"{Fore.RED}Deployment {name} can't start: port {port} is also used by {ports[port]}{Style.RESET_ALL}")
                continue
            if _port_open(int(port)):
                print(f"{Fore.RED}Deployment {name} can't start: port {port} is already in use. "
                      f"Is another `modulus run` still going?{Style.RESET_ALL}")
                continue
            ports[port] = name
        ready.append(name)
    if not ready:
        return False

    # Imported here: apply imports this module's siblings
    from modulus.cli.commands.apply import apply_ollama_models
    agents = list(dict.fromkeys(a for name in ready
                                for a in project.flow_agents(project.deployment_flows(project.deployments[name]))))
    if pull and not apply_ollama_models(project, agents):
        print(f"{Fore.RED}Some models couldn't be pulled, so nothing was started.{Style.RESET_ALL}")
        return False

    lives = {}
    for name in ready:
        print(f"[modulus] Starting deployment: {name}")
        # Reloads pull models the changed agents need, unless --no-pull
        live = LiveDeployment(name, Path("."), pull=apply_ollama_models if pull else None)
        try:
            live.start()
        except ReloadError as e:
            print(f"{Fore.RED}" + "\n".join(e.problems) + f"{Style.RESET_ALL}")
            continue
        lives[name] = live

    # One server per port, all sharing every deployment (the hub), so the chat page reaches them all
    servers = []
    for name, live in lives.items():
        config = live.deployment.config
        if not live.deployment.serves_http:
            continue
        run_file = write_run_file(Path("."), name, int(config.port))
        server = FastAPIServer(live, int(config.port), config.host, token=run_file["token"], hub=lives)
        try:
            server.start()
        except RuntimeError as e:
            remove_run_file(Path("."), name)
            print(f"{Fore.RED}{name}: {e}{Style.RESET_ALL}")
            continue
        servers.append((name, server))
        for node in live.deployment.nodes_of("api"):
            print(f"{Fore.GREEN}  {name}: POST http://localhost:{config.port}{node.path}{Style.RESET_ALL}  ({node.name})")

    chat_url = None
    for name, server in servers:
        if lives[name].deployment.nodes_of("chat"):
            chat_url = f"http://localhost:{lives[name].deployment.config.port}/"
            break
    if chat_url:
        print(f"{Fore.GREEN}  chat: {chat_url}{Style.RESET_ALL}  (switch between deployments at the top left)")
        if open_browser:
            webbrowser.open(chat_url)
    if servers:
        print("[modulus] Edit and save the files, then press Apply in `modulus config` (or run "
              "`modulus apply`) to update them without restarting.")

    for live in lives.values():
        live.deployment.run_text_nodes()

    if not servers:
        return bool(lives)

    # Treat `kill` like Ctrl+C so the servers shut down cleanly
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)

    try:
        for _, server in servers:
            server.wait()
    except KeyboardInterrupt:
        print("Shutting down...")
        for _, server in servers:
            server.stop()
    finally:
        for name, _ in servers:
            remove_run_file(Path("."), name)
    return True


def _port_open(port: int) -> bool:
    """Something already answers on this port (binding 0.0.0.0 can succeed even when 127.0.0.1 is taken)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def _check(project, config, flow_names) -> bool:
    """`modulus verify`, limited to the files this deployment uses. Prints what's wrong."""
    # Imported here: verify imports the CLI's other commands' modules
    from modulus.cli.commands.verify import verify_project

    used = {relative_path("deployment", config.name)}
    used |= {relative_path("flow", name) for name in flow_names}
    used |= {relative_path("agent", name) for name in project.flow_agents(flow_names)}
    problems = [p for p in verify_project(project) if p.split(": ", 1)[0] in used]
    if not problems:
        return True
    print(f"{Fore.RED}Deployment {config.name} can't start yet:{Style.RESET_ALL}")
    for problem in problems:
        print(f"  {problem}")
    print("Fix these (in `modulus config`, or the files), then run it again.")
    return False
