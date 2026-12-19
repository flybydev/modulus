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
import hashlib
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
from modulus.core.models.deployment import SERVER_NODES
from modulus.core.nodes import PROJECT_NODES_DIR
from modulus.core.process import is_pid_alive as _alive
from modulus.core.project import load_project, relative_path
from modulus.core.resources.deployment import Deployment, SessionLocks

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


def used_files(project, config) -> list[str]:
    """The files a deployment depends on: itself, its flows, their agents, and the agents' prompt files."""
    flows = project.deployment_flows(config)
    agents = project.flow_agents(flows)
    paths = [relative_path("deployment", config.name), "modulus.toml"]
    paths += [relative_path("flow", name) for name in flows]
    paths += [relative_path("agent", name) for name in agents]
    for name in agents:
        prompt = project.agents.get(name, {}).get("agent")
        if prompt is not None and prompt.prompt.startswith("@file:"):
            paths.append(prompt.prompt[len("@file:"):].strip())
    # The agents' function tools
    for name in agents:
        for tool in project.agents.get(name, {}).get("tool", {}).values():
            function = tool.params.get("function")
            if tool.type == "function" and isinstance(function, str) and "." in function:
                paths.append(function.rsplit(".", 1)[0] + ".py")
    # The project's own node types, and Python functions that steps and conditions call
    for flow in (project.flows[n] for n in flows if n in project.flows):
        for step in flow.steps.values():
            folder = Path(PROJECT_NODES_DIR) / step.type
            if not step.is_agent and (project.root / folder).is_dir():
                paths += [str(folder / f) for f in sorted(os.listdir(project.root / folder)) if f.endswith((".toml", ".py"))]
            functions = [step.params.get("function")] + [e.condition.function for e in step.next if e.condition] \
                + [r.condition.function for r in step.routes if r.condition]
            paths += [f.rsplit(".", 1)[0] + ".py" for f in functions if isinstance(f, str) and "." in f]
    return list(dict.fromkeys(paths))


def _fingerprint(root: Path, paths: list[str]) -> dict[str, str]:
    prints = {}
    for path in paths:
        try:
            prints[path] = hashlib.sha1((root / path).read_bytes()).hexdigest()
        except OSError:
            prints[path] = ""
    return prints


class LiveDeployment:
    def __init__(self, name: str | None = None, root: Path = Path("."),
                 pull: Callable[[Any, list[str]], bool] | None = None,
                 profile: str | None = None):
        self.root = root
        self.requested = name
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

    def _build(self, pull: bool = True) -> Deployment:
        # Imported here: the CLI package imports this module
        from modulus.core.verify import verify_project

        project = load_project(self.root, profile=self.profile)
        config = project.deployment(self.requested)
        flow_names = project.deployment_flows(config)
        paths = used_files(project, config)
        problems = [f"{path}: {error}" for path, error in project.errors.items() if path in paths]
        problems += [p for p in verify_project(project) if p.split(": ", 1)[0] in paths]
        if problems:
            raise ReloadError(problems)
        if pull and self.pull is not None and not self.pull(project, project.flow_agents(flow_names)):
            raise ReloadError(["Some Ollama models couldn't be pulled (see the modulus run output)"])

        flows, _, memories = build_flows(project, flow_names, self.deployment.memories if self.deployment else None)
        self._next_fingerprints = _fingerprint(self.root, paths)
        return Deployment(config, flows, memories, root=self.root, lock=self.lock, runs=self.runs,  # type: ignore[arg-type]  # SessionLocks
                          vars=project.vars.values)

    def start(self) -> Deployment:
        """Build the first version (`modulus run` pulls models before). Raises ReloadError (or ValueError) if it can't."""
        self.deployment = self._build(pull=False)
        self.fingerprints = self._next_fingerprints
        self.version, self.updated = 1, time.time()
        return self.deployment

    def reload(self) -> dict[str, Any]:
        """Rebuild from the files on disk and swap the new version in."""
        with self.reload_lock:
            # Check what changed before building, so an unchanged project isn't rebuilt
            try:
                project = load_project(self.root, profile=self.profile)
                paths = used_files(project, project.deployment(self.requested))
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
            if (new.config.port, new.config.host) != (old.port, old.host):
                notes.append(f"The port or host changed; it stays {old.host}:{old.port} until modulus run restarts")
                new.config.port, new.config.host = old.port, old.host
            had_server = any(n.type in SERVER_NODES for n in old.nodes.values())
            if not had_server and new.serves_http:
                notes.append("New api or web nodes need a restart: this modulus run isn't serving HTTP")
            self.deployment = new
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
            self.deployment = new
            self.fingerprints = self._next_fingerprints
            self.version += 1
            self.updated = time.time()
            return {"ok": True, "profile": self.profile, "version": self.version}

    def status(self) -> dict[str, Any]:
        return {"deployment": self.name, "version": self.version, "updated": self.updated,
                "changed": self.changed, "notes": self.notes}

    def summary(self) -> dict[str, Any]:
        """What the chat page lists for this deployment: its port, version and web (chat page) nodes."""
        assert self.deployment is not None
        info = self.deployment.info()
        return {**self.status(), "port": info["port"], "serves_http": self.deployment.serves_http,
                "chats": [{"name": n["name"], "title": n["title"], "path": n["path"], "flows": n["flows"],
                           "uploads": n.get("uploads", False)}
                          for n in info["nodes"] if n["type"] == "web"],
                "runs": [e.describe() for e in self.deployment.active_runs()]}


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
    What Apply does while `modulus run` is going: reload each running deployment (or just `wanted`)
    from the files, and start the project's other deployments, which were added, or couldn't
    start, since it began. One result per deployment: {deployment, port, ok, started?, ...}.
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
    names = list(project.deployments) + [path[len("deployments/"):-len(".toml")] for path in project.errors
                                         if path.startswith("deployments/")]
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
