# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A deployment that `modulus run` is serving, and can reload without stopping.

Reloading re-reads the deployment's files, checks them, pulls any new Ollama models, rebuilds
its agents and flows, and swaps the new deployment in. Requests already running finish on the
old one. Memories whose settings didn't change are carried over, so conversations continue.

While it runs, `modulus run` writes .modulus/run/<deployment>.json with its port and a secret
token. The editor's Apply button and `modulus apply` use it to find the deployment and reload it
through POST /_modulus/reload.
"""
import contextlib
import hashlib
import importlib
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from modulus.core.build import build_flows
from modulus.core.nodes import PROJECT_NODES_DIR
from modulus.core.process import is_pid_alive as _alive
from modulus.core.project import load_project, relative_path
from modulus.core.resources.deployment import Deployment, SessionLocks
from modulus.core.resources.registry import MissingSDK, sdks_later
from modulus.core.state import open_state

RUN_DIR = Path(".modulus") / "run"
RELOAD_ROUTE = "/_modulus/reload"
START_ROUTE = "/_modulus/start"
TEST_ROUTE = "/_modulus/test"
DEPLOYMENTS_ROUTE = "/_modulus/deployments"
TOKEN_HEADER = "X-Modulus-Token"


class ReloadError(Exception):
    """The files have problems, so the deployment wasn't changed."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _flow_file(name: str) -> str:
    """The file of a flow, or of the flow a service's "<flow>@<trigger>" copy comes from."""
    return relative_path("flow", name.split("@", 1)[0])


def _node_type_files(root: Path, node_type: str) -> list[str]:
    """A project's or an installed pack's node type folder files ("packs/<pack>/nodes/<type>/...")."""
    if "." in node_type:
        pack, name = node_type.split(".", 1)
        folder = Path("packs") / pack / PROJECT_NODES_DIR / name
    else:
        folder = Path(PROJECT_NODES_DIR) / node_type
    if not (root / folder).is_dir():
        return []
    return [str(folder / f) for f in sorted(os.listdir(root / folder)) if f.endswith((".toml", ".py"))]


def used_files(project, config) -> list[str]:
    """The files a deployment or flow service depends on: itself, its flows, their agents, and the agents' prompt files."""
    flows = project.deployment_flows(config)
    agents = project.flow_agents(flows)
    service = config.params.get("flow")
    paths = [] if service else [relative_path("deployment", config.name)]
    paths += ["modulus.toml"]
    paths += [_flow_file(name) for name in flows]
    if service:
        paths.insert(0, _flow_file(service))
    paths += [relative_path("agent", name) for name in agents]
    for name in agents:
        prompt = project.agents.get(name, {}).get("agent")
        if prompt is not None and prompt.prompt.startswith("@file:"):
            paths.append(prompt.prompt[len("@file:"):].strip())
    # Node types the deployment's own nodes (triggers, replies) use
    for node in config.nodes.values():
        if node.type == "node" and node.node_type:
            paths += _node_type_files(project.root, node.node_type)
    # The agents' function tools
    for name in agents:
        for tool in project.agents.get(name, {}).get("tool", {}).values():
            function = tool.params.get("function")
            if tool.type == "function" and isinstance(function, str) and "." in function:
                paths.append(function.rsplit(".", 1)[0] + ".py")
    # The project's own node types, and Python functions that steps and conditions call
    for flow in (project.flows[n] for n in flows if n in project.flows):
        for step in flow.steps.values():
            if not step.is_agent and not step.is_flow:
                paths += _node_type_files(project.root, step.type)
            functions = [step.params.get("function")] + [e.condition.function for e in step.next if e.condition] \
                + [r.condition.function for r in step.routes if r.condition]
            paths += [f.rsplit(".", 1)[0] + ".py" for f in functions if isinstance(f, str) and "." in f]
    return list(dict.fromkeys(paths))


def flow_files(project, name: str) -> list[str]:
    """The files flow `name` depends on (see used_files), whether or not it has triggers."""
    from modulus.core.models.deployment import DeploymentConfig, NodeConfig
    config = project.flow_service(name)
    if config is None:
        config = DeploymentConfig(name=name, nodes={name: NodeConfig(name, "flow", params={"flow": name})},
                                  params={"flow": name})
    return used_files(project, config)


def _fingerprint(root: Path, paths: list[str]) -> dict[str, str]:
    prints = {}
    for path in paths:
        try:
            prints[path] = hashlib.sha1((root / path).read_bytes()).hexdigest()
        except OSError:
            prints[path] = ""
    return prints


# What a project's checks and its build read, besides what its files name elsewhere (see used_files)
PROJECT_DIRS = ("agents", "flows", "functions", "nodes", "packs", "prompts", "skills")


def _stamp(path: str) -> tuple[int, int, int] | None:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size, found.st_ino


def _stamps(root: Path) -> dict[str, tuple[int, int, int] | None]:
    """When each of the project's own files was last written, to tell cheaply whether any changed, came or went."""
    paths = [entry.path for entry in os.scandir(root) if entry.is_file()]
    for name in PROJECT_DIRS:
        for folder, dirs, files in os.walk(root / name):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            paths += [os.path.join(folder, f) for f in files]
    return {path: _stamp(path) for path in paths}


class LoadedProject:
    """
    A project read from disk with the session's settings over it, which knows whether either changed since. Once its
    caller has verified it, LiveDeployment.start can build from it without loading and verifying it all again.
    """

    def __init__(self, root: Path, profile: str | None = None):
        from modulus.core import settings

        self.root, self.profile = root, profile
        # Before reading: a file written meanwhile counts as changed
        self._settings, self._stamps = settings.snapshot(), _stamps(root)
        self._used: dict[str, tuple[int, int, int] | None] = {}
        self.project = load_project(root, profile=profile)
        settings.apply_to_project(self.project)

    def watch(self, paths: list[str]) -> None:
        """Look at these files too (used_files: a prompt can be anywhere). Call it before verifying."""
        self._used = {path: _stamp(str(self.root / path)) for path in paths}

    def unchanged(self) -> bool:
        from modulus.core import settings

        return (settings.snapshot() == self._settings and _stamps(self.root) == self._stamps
                and all(_stamp(str(self.root / path)) == stamp for path, stamp in self._used.items()))


def runnable(project, name: str | None):
    """
    What `modulus run <name>` serves: a flow with triggers (see Project.flow_service). Raises
    ValueError naming the problem.
    """
    if name is None or name not in project.flows:
        error = project.errors.get(relative_path("flow", name or ""))
        raise ValueError(error or f"There's no flow called {name} (flows/{name}.toml)")
    config = project.flow_service(name)
    if config is None:
        raise ValueError(f"Flow {name} has no triggers, so there's nothing to serve: add a trigger "
                         f"node, or send it one request with -p")
    return config


class LiveDeployment:
    """A deployment, or a flow with triggers, that `modulus run` is serving (see the module docstring)."""

    def __init__(self, name: str | None = None, root: Path = Path("."),
                 pull: Callable[[Any, list[str]], bool] | None = None,
                 profile: str | None = None, defer_sdks: bool = False):
        self.root = root
        self.requested = name
        # Build without importing the providers' SDKs, so a chat shows its prompt sooner: load_sdks imports them
        self.defer_sdks = defer_sdks
        self._sdks: set[str] = set()          # left to import, for the version being served
        # Pulls missing Ollama models for a list of agents; returns False if one couldn't be pulled
        self.pull = pull
        self.profile = profile
        self.lock = SessionLocks()            # shared by every version of the deployment
        self.reload_lock = threading.Lock()   # one reload at a time
        self.runs: dict[str, Any] = {}        # requests in progress, across versions (Deployment.runs)
        self.deployment: Deployment | None = None
        self.version = 0
        self.updated = 0.0
        self.changed: list[str] = []          # files that changed in the last reload
        self.notes: list[str] = []            # what the last reload couldn't do, e.g. change the port
        self.fingerprints: dict[str, str] = {}

    @property
    def name(self) -> str:
        return self.deployment.name if self.deployment else (self.requested or "")

    def _build(self, pull: bool = True, verified: LoadedProject | None = None) -> Deployment:
        # Imported here: the CLI package imports this module
        from modulus.core import settings, telemetry
        from modulus.core.verify import is_advisory, verify_project

        if verified is not None and verified.unchanged():
            project = verified.project
        else:
            verified, project = None, load_project(self.root, profile=self.profile)
            # What the chat changed for this session (/set, /effort, /compact 2m) goes over the files
            settings.apply_to_project(project)
        try:
            config = runnable(project, self.requested)
        except ValueError as e:
            raise ReloadError([str(e)]) from e
        flow_names = project.deployment_flows(config)
        paths = used_files(project, config)
        if verified is None:
            problems = [f"{path}: {error}" for path, error in project.errors.items() if path in paths]
            # Advice (a model with no price) doesn't stop a flow: `modulus run` says it as the flow starts
            problems += [p for p in verify_project(project) if p.split(": ", 1)[0] in paths and not is_advisory(p)]
            if problems:
                raise ReloadError(problems)
        if pull and self.pull is not None and not self.pull(project, project.flow_agents(flow_names)):
            raise ReloadError(["Some Ollama models couldn't be pulled (see the modulus run output)"])

        try:
            with sdks_later() if self.defer_sdks else contextlib.nullcontext(set()) as sdks:
                flows, _, memories = build_flows(project, flow_names,
                                                 self.deployment.memories if self.deployment else None)
        except MissingSDK as e:
            raise ReloadError([str(e)]) from e
        self._sdks = sdks
        self._next_fingerprints = _fingerprint(self.root, paths)
        settings.use_profile(self.profile)
        return Deployment(config, flows, memories, root=self.root, lock=self.lock, runs=self.runs,  # type: ignore[arg-type]  # SessionLocks
                          vars=project.vars.values, state=open_state(self.root, {"state": project.vars.state}),
                          telemetry=telemetry.settings(project.vars.telemetry, project.vars.values))

    def start(self, verified: LoadedProject | None = None) -> Deployment:
        """
        Build the first version (`modulus run` pulls models before). Raises ReloadError (or ValueError) if it can't.
        `verified` is this project (same root and profile) as the caller loaded and verified it: it's built from
        unless something changed since. Every later build loads and verifies the files itself.
        """
        self.deployment = self._build(pull=False, verified=verified)
        self.fingerprints = self._next_fingerprints
        self.version, self.updated = 1, time.time()
        return self.deployment

    def load_sdks(self) -> None:
        """Import what defer_sdks left, in the background. One that fails says why when a request uses it."""
        modules, self._sdks = self._sdks, set()

        def load() -> None:
            for module in sorted(modules):
                with contextlib.suppress(Exception):
                    importlib.import_module(module)

        if modules:
            threading.Thread(target=load, name="modulus-sdks", daemon=True).start()

    def _swap_in(self, new: Deployment) -> None:
        """Serve `new` from now on, moving the sweeper to it: it resumes queued runs and fires schedules as `new` says."""
        old, self.deployment = self.deployment, new
        if old is not None and old.sweeping:
            old.stop_sweeper()
            new.start_sweeper()
        self.load_sdks()

    def reload(self) -> dict[str, Any]:
        """Rebuild from the files on disk and swap the new version in."""
        with self.reload_lock:
            # Check what changed before building, so an unchanged project isn't rebuilt
            try:
                project = load_project(self.root, profile=self.profile)
                paths = used_files(project, runnable(project, self.requested))
            except ValueError as e:
                return {"ok": False, "problems": [str(e)], "version": self.version}
            changed = sorted(path for path, digest in _fingerprint(self.root, paths).items()
                             if self.fingerprints.get(path) != digest)
            changed += sorted(set(self.fingerprints) - set(paths))
            if not changed:
                return {"ok": True, "changed": [], "version": self.version, "notes": []}

            try:
                new = self._build()
            except ReloadError as e:
                return {"ok": False, "problems": e.problems, "version": self.version}
            except Exception as e:
                return {"ok": False, "problems": [f"{type(e).__name__}: {e}"], "version": self.version}

            notes = []
            assert self.deployment is not None
            old = self.deployment.config
            if (new.config.port, new.config.host) != (old.port, old.host) or new.ports() != self.deployment.ports():
                notes.append("The ports or host changed; they stay as they were until modulus run restarts")
                new.config.port, new.config.host = old.port, old.host
                if "ports" in old.params:
                    new.config.params["ports"] = old.params["ports"]
            had_server = self.deployment.serves_http
            if not had_server and new.serves_http:
                notes.append("New api, web, or source nodes need a restart: this modulus run isn't serving HTTP")
            self._swap_in(new)
            self.fingerprints = self._next_fingerprints
            self.version += 1
            self.updated = time.time()
            self.changed, self.notes = changed, notes
            print(f"[modulus] Reloaded {new.name} (version {self.version}): {', '.join(changed)}", flush=True)
            for note in notes:
                print(f"[modulus] {note}", flush=True)
            return {"ok": True, "changed": changed, "version": self.version, "notes": notes}

    def profiles(self) -> dict[str, dict[str, str]]:
        """Named [profile.<name>] tables currently defined in modulus.toml."""
        project = load_project(self.root)
        if "modulus.toml" in project.errors:
            raise ValueError(f"modulus.toml: {project.errors['modulus.toml']}")
        return dict(project.vars.profiles)

    def set_profile(self, profile: str | None) -> dict[str, Any]:
        """Switch to a named [profile.<name>] (or None for default [vars]) and rebuild in place."""
        with self.reload_lock:
            old_profile = self.profile
            self.profile = profile
            try:
                new = self._build()
            except ReloadError as e:
                self.profile = old_profile
                return {"ok": False, "problems": e.problems, "version": self.version}
            except ValueError as e:
                self.profile = old_profile
                return {"ok": False, "problems": [str(e)], "version": self.version}
            except Exception as e:
                self.profile = old_profile
                return {"ok": False, "problems": [f"{type(e).__name__}: {e}"], "version": self.version}

            assert self.deployment is not None
            old = self.deployment.config
            if (new.config.port, new.config.host) != (old.port, old.host):
                new.config.port, new.config.host = old.port, old.host
            self._swap_in(new)
            self.fingerprints = self._next_fingerprints
            self.version += 1
            self.updated = time.time()
            return {"ok": True, "profile": self.profile, "version": self.version}

    def apply_settings(self) -> dict[str, Any]:
        """
        Rebuild in place with this session's changed settings (modulus.core.settings), for the next request.
        Requests already running keep the agents they started with.
        """
        with self.reload_lock:
            try:
                new = self._build(pull=False)
            except ReloadError as e:
                return {"ok": False, "problems": e.problems, "version": self.version}
            except Exception as e:
                return {"ok": False, "problems": [f"{type(e).__name__}: {e}"], "version": self.version}
            assert self.deployment is not None
            old = self.deployment.config
            if (new.config.port, new.config.host) != (old.port, old.host):
                new.config.port, new.config.host = old.port, old.host
            self._swap_in(new)
            self.fingerprints = self._next_fingerprints
            self.version += 1
            self.updated = time.time()
            return {"ok": True, "version": self.version}

    def ports(self) -> dict[int, list[str]]:
        """The ports it serves HTTP on, and the trigger nodes each one serves."""
        assert self.deployment is not None
        return self.deployment.ports()

    def status(self) -> dict[str, Any]:
        return {"deployment": self.name, "version": self.version, "updated": self.updated,
                "changed": self.changed, "notes": self.notes}

    def summary(self) -> dict[str, Any]:
        """What the chat page lists for this deployment: its port, version and web (chat page) nodes."""
        assert self.deployment is not None
        info = self.deployment.info()
        return {**self.status(), "port": info["port"], "serves_http": self.deployment.serves_http,
                "chats": [{"name": n["name"], "title": n["title"], "path": n["path"], "flows": n["flows"]}
                          for n in info["nodes"] if n["type"] == "web"],
                "runs": [e.describe() for e in self.deployment.active_runs()]}


# A flow with triggers that `modulus run` is serving (the same class: deployments go away in 0.23)
LiveFlow = LiveDeployment


# ----------------------------
# Finding running deployments
# ----------------------------

def write_run_file(root: Path, name: str, port: int) -> dict[str, Any]:
    """Record a running deployment so `modulus apply` and the editor can reach it."""
    info = {"deployment": name, "port": port, "pid": os.getpid(), "token": secrets.token_urlsafe(24),
            "started": time.time()}
    folder = root / RUN_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    # Only this user can read the token
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(info, f)
    return info


def remove_run_file(root: Path, name: str) -> None:
    path = root / RUN_DIR / f"{name}.json"
    try:
        if json.loads(path.read_text()).get("pid") == os.getpid():
            path.unlink()
    except (OSError, ValueError):
        pass


def running_deployments(root: Path = Path(".")) -> list[dict[str, Any]]:
    """Deployments of this project that `modulus run` is serving right now."""
    found = []
    for path in sorted((root / RUN_DIR).glob("*.json")):
        try:
            info = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if _alive(int(info.get("pid", 0))):
            found.append(info)
        else:
            path.unlink(missing_ok=True)   # left behind by a run that was killed
    return found


def request_reload(info: dict[str, Any], timeout: float = 900) -> dict[str, Any]:
    """Ask a running deployment to reload. Pulling a new model can take minutes, hence the long timeout."""
    return _post(info, RELOAD_ROUTE, {}, timeout)


def request_start(info: dict[str, Any], name: str, timeout: float = 900) -> dict[str, Any]:
    """Ask the `modulus run` serving a running deployment (`info`) to start deployment `name` too."""
    return _post(info, START_ROUTE, {"deployment": name}, timeout)


def apply_running(root: Path = Path("."), wanted: str | None = None) -> list[dict[str, Any]]:
    """
    What Apply does while `modulus run` is going: reload each running flow (or just `wanted`) from
    the files, and start the project's other flows with triggers, which were added, or couldn't
    start, since it began. One result per flow: {deployment, port, ok, started?, ...}.
    """
    running = running_deployments(root)
    results = [{"deployment": r["deployment"], "port": r["port"], **request_reload(r)}
               for r in running if wanted in (None, r["deployment"])]
    if not running:
        return results
    # Everything that `modulus run` has going, including deployments that don't serve HTTP
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{running[0]['port']}{DEPLOYMENTS_ROUTE}", timeout=10) as response:
            going = {d["deployment"] for d in json.loads(response.read())}
    except (urllib.error.URLError, OSError, ValueError):
        return results
    project = load_project(root)
    # The flows with triggers: what `modulus run` can serve
    names = [n for n in project.flows if "." not in n and "@" not in n and project.flow_triggers(n)]
    for name in names:
        if name not in going and wanted in (None, name):
            results.append({"deployment": name, "started": True, **request_start(running[0], name)})
    return results


def _post(info: dict[str, Any], route: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{info['port']}{route}", data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", TOKEN_HEADER: info["token"]})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except ValueError:
            return {"ok": False, "problems": [f"HTTP {e.code}"]}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "problems": [f"Couldn't reach the deployment on port {info['port']}: {getattr(e, 'reason', e)}"]}
