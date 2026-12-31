# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The flows one `modulus run` serves: starting each one's triggers, keeping them up, and stopping them."""
import socket
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from colorama import Fore, Style

from modulus.cli.output import print_error
from modulus.core import settings
from modulus.core.models.deployment import DeploymentConfig
from modulus.core.project import Project, relative_path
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

if TYPE_CHECKING:
    from modulus.core.serving.fastapi_runtime import FastAPIServer


def running(live: LiveDeployment) -> Deployment:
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

    def start(self, name: str) -> dict[str, Any]:
        """
        Check, pull models for, and start one flow's triggers. Returns {"ok", "deployment", "port",
        "problems"} ("deployment" is the flow's name); problems are printed too.
        """
        try:
            with self.lock:
                port = self._start(name)
        except ReloadError as e:
            print_error(f"Flow {name} can't start:")
            for problem in e.problems:
                print(f"  {problem}")
            return {"ok": False, "deployment": name, "port": None, "problems": e.problems}
        live = self.lives[name]
        for node in running(live).nodes_of("api"):
            served_on = next((p for p, nodes in live.ports().items() if node.name in nodes), port)
            print(f"{Fore.GREEN}  {name}: POST http://localhost:{served_on}{node.path}{Style.RESET_ALL}  ({node.name})")
        return {"ok": True, "deployment": name, "port": port, "problems": []}

    def _start(self, name: str) -> int | None:
        """Start a flow, and return its first port (None: it serves nothing over HTTP). ReloadError when it can't."""
        if name in self.lives:
            raise ReloadError(["it's already running"])
        try:
            # With the settings changed before a /restart: checked, and their models pulled, like the files' own
            loaded = LoadedProject(Path("."), self.profile)
            project = loaded.project
            if name not in project.flows:
                raise ReloadError([project.errors.get(relative_path("flow", name)) or f"there's no flow called {name}"])
            config = runnable(project, name)
        except ValueError as e:
            raise ReloadError([str(e)]) from e
        loaded.watch(used_files(project, config))
        if problems := verify_problems(project, config):
            raise ReloadError(problems)
        ports = self._free_ports(project, config)

        # Imported here: apply imports this module's siblings
        from modulus.cli.commands.apply import apply_ollama_models
        if self.pull and not apply_ollama_models(project, project.flow_agents(project.deployment_flows(config))):
            raise ReloadError(["some Ollama models couldn't be pulled"])

        print(f"[modulus] Starting flow: {name}")
        # Reloads pull models the changed agents need, unless --no-pull
        live = LiveDeployment(name, Path("."), pull=apply_ollama_models if self.pull else None, profile=self.profile,
                              defer_sdks=self.defer_sdks and any(n.type == "terminal" for n in config.nodes.values()))
        live.start(verified=loaded)
        if ports:
            self._serve(live, name, ports, config.host)
        else:
            running(live).sweeper.start()
        self.lives[name] = live
        return ports[0] if ports else None

    def _free_ports(self, project: Project, config: DeploymentConfig) -> list[int]:
        """The ports the flow's triggers name. ReloadError when one of them is taken."""
        from modulus.core.nodes import resolve_references
        wanted = sorted({int(resolve_references(v, project.vars.values)) for v in config.params.get("ports", {}).values()})
        used = {port: name for name, live in self.lives.items() for port in running(live).ports()}
        for port in wanted:
            if port in used:
                raise ReloadError([f"port {port} is also used by {used[port]}; give it another port"])
            if _port_open(port):
                raise ReloadError([f"port {port} is already in use (by another program, or another `modulus run`)"])
        return wanted

    def _serve(self, live: LiveDeployment, name: str, ports: list[int], host: str) -> None:
        """Serve the flow's triggers on their ports: all of them, or none and ReloadError."""
        # Imported here: a terminal chat serves nothing over HTTP, and starts faster without the web stack
        from modulus.core.serving.fastapi_runtime import FastAPIServer
        run_file = write_run_file(Path("."), name, ports[0])
        for port in ports:
            # Every server shares the hub, so the chat page on any port reaches every deployment
            server = FastAPIServer(live, port, host, token=run_file["token"], hub=self.lives,
                                   starter=lambda other: self.start(other), per_port=True)
            try:
                server.start()
            except RuntimeError as e:
                for started_name, started in self.servers:
                    if started_name == name:
                        started.stop()
                self.servers = [(other, started) for other, started in self.servers if other != name]
                remove_run_file(Path("."), name)
                raise ReloadError([f"port {port}: {e}"]) from e
            self.servers.append((name, server))
            print(f"{Fore.GREEN}  {name}: port {port} serves {', '.join(live.ports().get(port, []))}{Style.RESET_ALL}")

    def scheduled(self) -> list[str]:
        """Flows with schedules: they run on their own, so `modulus run` stays up for them."""
        return [name for name, live in self.lives.items() if running(live).scheduled_nodes()]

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
            running(live).sweeper.stop()
        for name, _ in self.servers:
            remove_run_file(Path("."), name)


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


def verify_problems(project: Project, config: DeploymentConfig) -> list[str]:
    """`modulus verify`, limited to the files this flow uses."""
    from modulus.core.verify import is_advisory, verify_project

    used = set(used_files(project, config))
    found = verify_project(project)
    # Advice (a model with no price) is said once and doesn't stop the flow
    for problem in found:
        if is_advisory(problem) and any(file in problem for file in used):
            print(f"[modulus] warning: {problem}")
    return [p for p in found if not is_advisory(p) and p.split(": ", 1)[0] in used]


def _port_open(port: int) -> bool:
    """Something already answers on this port (binding 0.0.0.0 can succeed even when 127.0.0.1 is taken)."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False
