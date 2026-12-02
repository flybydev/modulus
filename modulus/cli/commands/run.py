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
    Start a deployment: pull the Ollama models its agents need, serve its api and chat nodes,
    open its chat pages, and run its text nodes once. Returns False if it couldn't start.

    While it serves HTTP, `modulus apply` and the editor's Apply button can reload it from the
    files on disk without stopping it (see modulus.core.live).
    """
    if not Path(PROJECT_FILE).is_file():
        print(f"No {PROJECT_FILE} in this directory. Run `modulus init` first.")
        return False

    try:
        project = load_project(".", strict=True)
        config = project.deployment(deployment_name)
    except ValueError as e:
        print(f"{Fore.RED}{e}{Style.RESET_ALL}")
        return False

    flow_names = project.deployment_flows(config)
    if not _check(project, config, flow_names):
        return False
    # Imported here: apply imports this module's siblings
    from modulus.cli.commands.apply import apply_ollama_models
    if pull:
        if not apply_ollama_models(project, project.flow_agents(flow_names)):
            print(f"{Fore.RED}Some models couldn't be pulled, so the deployment wasn't started.{Style.RESET_ALL}")
            return False

    serves_http = any(n.type in ("api", "chat") for n in config.nodes.values())
    if serves_http and config.port is not None and _port_open(int(config.port)):
        print(f"{Fore.RED}Port {config.port} is already in use. Is another `modulus run` still going?{Style.RESET_ALL}")
        return False

    print(f"[modulus] Starting deployment: {config.name}")
    # Reloads pull models the changed agents need, unless --no-pull
    live = LiveDeployment(config.name, Path("."), pull=apply_ollama_models if pull else None)
    try:
        deployment = live.start()
    except ReloadError as e:
        print(f"{Fore.RED}" + "\n".join(e.problems) + f"{Style.RESET_ALL}")
        return False

    server = None
    if deployment.serves_http:
        if config.port is None:
            print(f"{Fore.RED}deployments/{config.name}.toml needs a port under [deployment] to serve "
                  f"its api and chat nodes{Style.RESET_ALL}")
            return False
        run_file = write_run_file(Path("."), config.name, int(config.port))
        server = FastAPIServer(live, int(config.port), config.host, token=run_file["token"])
        try:
            server.start()
        except RuntimeError as e:
            remove_run_file(Path("."), config.name)
            print(f"{Fore.RED}{e}{Style.RESET_ALL}")
            return False
        for node in deployment.nodes_of("api"):
            print(f"{Fore.GREEN}  POST http://localhost:{config.port}{node.path}{Style.RESET_ALL}  ({node.name})")
        for node in deployment.nodes_of("chat"):
            url = f"http://localhost:{config.port}{node.path}"
            print(f"{Fore.GREEN}  chat  {url}{Style.RESET_ALL}")
            if open_browser:
                webbrowser.open(url)
        print("[modulus] Edit and save the files, then press Apply in `modulus config` (or run "
              "`modulus apply`) to update it without restarting.")

    deployment.run_text_nodes()

    if server is None:
        return True

    # Treat `kill` like Ctrl+C so the server shuts down cleanly
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)

    try:
        server.wait()
    except KeyboardInterrupt:
        print("Shutting down...")
        server.stop()
    finally:
        remove_run_file(Path("."), config.name)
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
