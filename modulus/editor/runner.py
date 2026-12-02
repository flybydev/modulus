"""
Runs `modulus apply` then `modulus run` for the editor, and forwards chat messages to the
deployment it starts.
"""
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

MAX_LOG_LINES = 5000
MEMORY_ROUTE = "/_modulus/memory"
# Agent flows with tool calls on local models can take minutes
REQUEST_TIMEOUT = 900


class Runner:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.proc: Optional[subprocess.Popen] = None
        self.phase: Optional[str] = None   # "apply" or "run": which command self.proc is
        self.pulling = False               # apply is downloading a model
        self.launcher: Optional[threading.Thread] = None
        self.port: Optional[int] = None
        self.endpoints: List[Dict[str, Any]] = []
        self.config_mtime = 0.0
        self.stopped = False       # True when the editor stopped the process on purpose
        self.logs: List[str] = []
        self.log_base = 0          # number of lines dropped from the front of `logs`
        self.lock = threading.Lock()

    # ----------------------------
    # Process
    # ----------------------------

    def _log(self, line: str) -> None:
        with self.lock:
            self.logs.append(line)
            overflow = len(self.logs) - MAX_LOG_LINES
            if overflow > 0:
                del self.logs[:overflow]
                self.log_base += overflow

    def _spawn(self, command: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-m", "modulus.main", command],
            cwd=self.config_path.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )

    def _launch(self, commands) -> None:
        """`modulus apply` (pulls missing models), then `modulus run` if that succeeded."""
        for command in commands:
            with self.lock:
                if self.stopped:
                    return
                self.phase = command
                self.proc = self._spawn(command)
                proc = self.proc
            self._log(f"$ modulus {command}  ({self.config_path.parent})")
            for line in proc.stdout:
                line = line.rstrip("\n")
                if command == "apply" and "pulling ollama model" in line:
                    self.pulling = True
                self._log(line)
            code = proc.wait()
            self.pulling = False
            if command == "apply" and code != 0 and not self.stopped:
                self._log("[modulus] apply failed, so the deployment wasn't started. Fix the problem above and press Run again.")
                return
        if command == "run":
            self._log(f"[modulus] process exited with code {code}")

    def _deployment(self) -> Dict[str, Any]:
        """The port and tasks `modulus run` will serve: it only starts the deployment named `default`."""
        from modulus.core.parser import TomlParser

        config = TomlParser().parse(str(self.config_path))
        deployment = config.get("deployment", {}).get("default")
        if deployment is None:
            raise ValueError("`modulus run` starts the deployment named `default`, and this config has none")

        tasks = config.get("task", {})
        endpoints = []
        for exposed in deployment.expose:
            task = tasks.get(exposed.removeprefix("task."))
            if task is not None:
                endpoints.append({
                    "task": task.name,
                    "path": f"/{task.name}",
                    "flow": task.flow,
                    "description": task.description,
                    "input_schema": task.input_schema,
                })
        # Plain types: tomlkit's Integer is rejected by `socket` and these go out as JSON
        return {"port": int(deployment.port), "endpoints": json.loads(json.dumps(endpoints))}

    def busy(self) -> bool:
        """Applying or running."""
        return (self.launcher is not None and self.launcher.is_alive()) or \
            (self.proc is not None and self.proc.poll() is None)

    def running(self) -> bool:
        """The deployment process (not apply) is up."""
        return self.phase == "run" and self.proc is not None and self.proc.poll() is None

    def apply(self) -> Optional[str]:
        """Only pull missing models (`modulus apply`); returns an error message if it can't run now."""
        if self.busy():
            return "The deployment is running. Run already pulls missing models; Restart to apply changes."
        with self.lock:
            self.logs = []
            self.log_base = 0
        self._launch_thread(("apply",))
        return None

    def _launch_thread(self, commands) -> None:
        self.stopped = False
        self.phase, self.proc = None, None
        self.launcher = threading.Thread(target=self._launch, args=(commands,), daemon=True)
        self.launcher.start()

    def start(self) -> Optional[str]:
        """Pull missing models and start `modulus run`; returns an error message if it can't be started."""
        if self.busy():
            return None
        try:
            deployment = self._deployment()
        except Exception as e:
            return str(e)

        if _port_open(deployment["port"]):
            return f"Port {deployment['port']} is already in use. Is another `modulus run` still going?"

        with self.lock:
            self.logs = []
            self.log_base = 0
        self.port = deployment["port"]
        self.endpoints = deployment["endpoints"]
        self.config_mtime = self.config_path.stat().st_mtime
        self._launch_thread(("apply", "run"))
        return None

    def stop(self) -> None:
        if not self.busy():
            return
        with self.lock:
            # Also stops the launcher from moving on from apply to run
            self.stopped = True
            proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if self.launcher is not None:
            self.launcher.join(timeout=5)

    def status(self, since: int = 0) -> Dict[str, Any]:
        if self.launcher is None:
            state, code = "idle", None
        elif self.busy() and self.phase != "run":
            state, code = ("pulling" if self.pulling else "starting"), None
        elif self.busy():
            state, code = ("running" if _port_open(self.port) else "starting"), None
        elif self.phase == "apply" and self.proc is not None and self.proc.returncode == 0:
            state, code = "idle", None   # an Apply on its own finished
        else:
            state, code = ("stopped" if self.stopped else "exited"), self.proc.returncode if self.proc else None

        with self.lock:
            start = max(0, since - self.log_base)
            lines = self.logs[start:]
            total = self.log_base + len(self.logs)

        return {
            "state": state,
            "code": code,
            "phase": self.phase,
            "port": self.port,
            "endpoints": self.endpoints,
            "config_mtime": self.config_mtime,
            "logs": lines,
            "log_total": total,
            "log_reset": since > total,
        }

    # ----------------------------
    # Chat
    # ----------------------------

    def send(self, task: str, body: Dict[str, Any]) -> Dict[str, Any]:
        """POST `body` to the running deployment's /<task> route, exactly as the README's curl example does."""
        url = f"http://localhost:{self.port}/{task}"
        data = json.dumps(body)
        curl = (f"curl -X POST {url} \\\n     -H \"Content-Type: application/json\" \\\n"
                f"     -d {shlex.quote(data)}")

        if not self.running():
            return {"error": "The deployment isn't running.", "curl": curl}

        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/{task}",
            data=data.encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            return {"error": f"Request failed: {getattr(e, 'reason', e)}", "curl": curl,
                    "elapsed": time.monotonic() - started}

        text = raw.decode("utf-8", errors="replace")
        try:
            result: Any = json.loads(text)
        except ValueError:
            result = text
        return {"status": status, "result": result, "curl": curl, "elapsed": time.monotonic() - started}

    # ----------------------------
    # Memory inspector
    # ----------------------------

    def memory(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Forward a request to the deployment's /_modulus/memory routes (see fastapi_runtime)."""
        if method not in ("GET", "POST", "DELETE") or not path.startswith(MEMORY_ROUTE):
            return {"error": "Only the deployment's memory routes can be reached this way."}
        if not self.running():
            return {"error": "The deployment isn't running."}

        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            # Searching embeds the query, which can be slow the first time a local model loads
            with urllib.request.urlopen(request, timeout=120) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            return {"error": f"Request failed: {getattr(e, 'reason', e)}"}

        try:
            result: Any = json.loads(raw)
        except ValueError:
            result = raw.decode("utf-8", errors="replace")
        if status >= 400:
            detail = result.get("detail") if isinstance(result, dict) else result
            return {"error": str(detail), "status": status}
        return {"status": status, "result": result}


def _port_open(port: Optional[int]) -> bool:
    if port is None:
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False
