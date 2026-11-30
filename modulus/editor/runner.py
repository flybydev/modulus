"""
Runs `modulus run` for the editor and forwards chat messages to the deployment it starts.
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
# Agent flows with tool calls on local models can take minutes
REQUEST_TIMEOUT = 900


class Runner:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.proc: Optional[subprocess.Popen] = None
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

    def _read_output(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            self._log(line.rstrip("\n"))
        code = proc.wait()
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

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> Optional[str]:
        """Start `modulus run`; returns an error message if it can't be started."""
        if self.running():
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

        self.stopped = False
        self._log(f"$ modulus run  ({self.config_path.parent})")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "modulus.main", "run"],
            cwd=self.config_path.parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
        )
        threading.Thread(target=self._read_output, args=(self.proc,), daemon=True).start()
        return None

    def stop(self) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        self.stopped = True
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def status(self, since: int = 0) -> Dict[str, Any]:
        if self.proc is None:
            state, code = "idle", None
        elif self.proc.poll() is not None:
            state, code = ("stopped" if self.stopped else "exited"), self.proc.returncode
        else:
            state, code = ("running" if _port_open(self.port) else "starting"), None

        with self.lock:
            start = max(0, since - self.log_base)
            lines = self.logs[start:]
            total = self.log_base + len(self.logs)

        return {
            "state": state,
            "code": code,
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


def _port_open(port: Optional[int]) -> bool:
    if port is None:
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False
