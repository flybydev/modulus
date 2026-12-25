# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A small language server client (JSON-RPC over stdio), for the references tool: a server knows which `render` a
line means, where a search only sees the word. One server per workspace and language, started the first time it's
needed and kept until modulus exits. Every wait is short: the caller has a search to fall back on.
"""
import atexit
import itertools
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from code_tools.state import project_env, sandboxed

# By file suffix: the language's id in the protocol, and the servers to look for, best first
SERVERS: dict[str, tuple[str, list[list[str]]]] = {
    ".py": ("python", [["pyright-langserver", "--stdio"], ["pylsp"]]),
}
# For a whole question, starting the server included
TIMEOUT = 10.0
# How long a server that just started may take to find the workspace's files. Until then it answers with nothing
INDEX_WAIT = 3.0
RETRY_DELAY = 0.3
# How long after a file was created or changed the server may still answer without it: it reads them again later
REREAD_WAIT = 30.0
# Each flow and delegated worker has a worktree of its own, and a server takes hundreds of megabytes
MAX_SERVERS = 4
# pyright's log line once it knows the workspace's files
INDEXED = re.compile(r"^(Found \d+ source files?|No source files found)")


class ServerError(Exception):
    """The language server isn't there, failed, or took too long: use the search instead."""


def _wait(ready: Callable[[float], bool], deadline: float, stopped: Callable[[], bool] | None) -> bool:
    """Wait for `ready(seconds)` to say yes, until `deadline`. Raises Stopped when the request is stopped."""
    while not ready(max(0.01, min(0.2, deadline - time.monotonic()))):
        if stopped is not None and stopped():
            from modulus.core.resources.agent import Stopped
            raise Stopped()
        if time.monotonic() >= deadline:
            return False
    return True


class LanguageServer:
    def __init__(self, argv: list[str], root: Path, language: str, env: dict[str, str]):
        self.name = Path(argv[0]).name
        self.root = root
        self.language = language
        self.closed = False
        self.timeouts = 0
        self.fresh = True       # it has found nothing yet, so finding nothing may mean it's still indexing
        self.indexed = threading.Event()
        self._seen: dict[str, tuple[int, int]] | None = None
        self._told: dict[str, float] = {}       # files created or changed since it started, and when it was told
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._waiting: dict[int, queue.Queue[dict[str, Any]]] = {}
        # Written by a thread: a server that stops reading would block the tool once the pipe is full
        self._outgoing: queue.Queue[bytes] = queue.Queue()
        self.process = subprocess.Popen(sandboxed(f"exec {shlex.join(argv)}", root), cwd=root, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                                        env={**os.environ, **env})
        threading.Thread(target=self._write, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()

    def start(self, deadline: float, stopped: Callable[[], bool] | None = None) -> None:
        uri = self.root.as_uri()
        self.request("initialize", {"processId": os.getpid(), "rootUri": uri, "rootPath": str(self.root),
                                    "capabilities": {}, "workspaceFolders": [{"uri": uri, "name": self.root.name}]},
                     deadline, stopped)
        self.notify("initialized", {})

    def stop(self) -> None:
        self.closed = True
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            self.process.wait(2)
        except subprocess.TimeoutExpired:
            pass

    # ---------- messages ----------

    def _send(self, message: dict[str, Any]) -> None:
        body = json.dumps({"jsonrpc": "2.0", **message}).encode()
        self._outgoing.put(b"Content-Length: %d\r\n\r\n" % len(body) + body)

    def _write(self) -> None:
        assert self.process.stdin is not None
        while True:
            data = self._outgoing.get()
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (OSError, ValueError):
                return

    def _receive(self) -> dict[str, Any] | None:
        """The server's next message, or None when it closed its output."""
        assert self.process.stdout is not None
        length = 0
        while line := self.process.stdout.readline():
            header = line.strip()
            if not header:
                body = self.process.stdout.read(length)
                return json.loads(body) if len(body) == length else None
            name, _, value = header.partition(b":")
            if name.lower() == b"content-length":
                length = int(value)
        return None

    def _read(self) -> None:
        try:
            while (message := self._receive()) is not None:
                if "method" not in message:
                    box = self._waiting.get(message.get("id", -1))
                    if box is not None:
                        box.put(message)
                elif "id" in message:
                    # It asks for settings, to register a capability, ...: no answer would leave it waiting
                    items = (message.get("params") or {}).get("items")
                    result = [None] * len(items) if message["method"] == "workspace/configuration" and items else None
                    self._send({"id": message["id"], "result": result})
                elif message["method"] == "window/logMessage":
                    if INDEXED.match(str((message.get("params") or {}).get("message"))):
                        self.indexed.set()
        except (OSError, ValueError, AttributeError, TypeError):
            pass        # not the protocol: the same as a server that went away
        finally:
            self.closed = True
            for box in list(self._waiting.values()):
                box.put({"error": {"message": "it exited"}})

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"method": method, "params": params})

    def request(self, method: str, params: dict[str, Any], deadline: float,
                stopped: Callable[[], bool] | None = None) -> Any:
        """A request's result. Raises ServerError when it fails or isn't answered by `deadline`."""
        number = next(self._ids)
        box: queue.Queue[dict[str, Any]] = queue.Queue()
        self._waiting[number] = box
        try:
            self._send({"id": number, "method": method, "params": params})
            while True:
                try:
                    answer = box.get(timeout=max(0.01, min(0.2, deadline - time.monotonic())))
                    break
                except queue.Empty:
                    if self.closed:
                        raise ServerError(f"{self.name} exited") from None
                    if stopped is not None and stopped():
                        from modulus.core.resources.agent import Stopped
                        self.notify("$/cancelRequest", {"id": number})
                        raise Stopped() from None
                    if time.monotonic() >= deadline:
                        self.timeouts += 1
                        self.notify("$/cancelRequest", {"id": number})
                        raise ServerError(f"{self.name} took too long") from None
        finally:
            self._waiting.pop(number, None)
        if answer.get("error"):
            raise ServerError(f"{self.name} failed: {str(answer['error'].get('message'))[:200]}")
        return answer.get("result")

    # ---------- references ----------

    def _sync(self, files: dict[str, tuple[int, int]]) -> None:
        """Tell the server which files changed on disk since the last question: edits don't go through it."""
        seen, self._seen = self._seen, files
        if seen is None:
            return
        changes = [(name, 1 if name not in seen else 2) for name, stamp in files.items() if seen.get(name) != stamp]
        changes += [(name, 3) for name in seen if name not in files]
        if changes:
            self.fresh = self.fresh or any(kind == 1 for _, kind in changes)
            now = time.monotonic()
            self._told.update({name: now for name, kind in changes if kind != 3})
            self.notify("workspace/didChangeWatchedFiles", {"changes": [
                {"uri": (self.root / name).as_uri(), "type": kind} for name, kind in changes]})

    def references(self, places: list[tuple[str, int, int]], files: dict[str, tuple[int, int]], deadline: float,
                   stopped: Callable[[], bool] | None = None) -> tuple[set[tuple[str, int]], set[str]]:
        """
        Where the symbols at `places` (file, line and column from 0, in UTF-16 units) are used in the workspace, as
        (file, line from 1), and the files changed so recently that the answer may leave out what's in them now.
        `files` has every file of the language with its modification time and size.
        """
        if not _wait(lambda seconds: self._lock.acquire(timeout=seconds), deadline, stopped):
            raise ServerError(f"{self.name} is busy")
        try:
            self._sync(files)
            if self.fresh and self.name.startswith("pyright"):
                _wait(self.indexed.wait, min(deadline, time.monotonic() + INDEX_WAIT), stopped)
            retry_until = min(deadline, time.monotonic() + INDEX_WAIT)
            while True:
                found: set[tuple[str, int]] = set()
                for name, line, column in places:
                    found |= self._references(name, line, column, deadline, stopped)
                if found:
                    self.fresh = False
                if found or not self.fresh or time.monotonic() + RETRY_DELAY >= retry_until:
                    self.timeouts = 0
                    now = time.monotonic()
                    return found, {name for name, at in self._told.items() if name in files and now - at < REREAD_WAIT}
                time.sleep(RETRY_DELAY)
        finally:
            self._lock.release()

    def _references(self, name: str, line: int, column: int, deadline: float,
                    stopped: Callable[[], bool] | None) -> set[tuple[str, int]]:
        uri = (self.root / name).as_uri()
        try:
            text = (self.root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ServerError(f"{name} couldn't be read: {exc}") from exc
        # Open only while asking: the text of an open file comes from the client, and would go stale
        self.notify("textDocument/didOpen", {"textDocument": {"uri": uri, "languageId": self.language, "version": 1,
                                                              "text": text}})
        try:
            result = self.request("textDocument/references", {
                "textDocument": {"uri": uri}, "position": {"line": line, "character": column},
                "context": {"includeDeclaration": False}}, deadline, stopped)
        finally:
            self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        found = set()
        try:
            for location in result or []:
                path = Path(unquote(urlparse(location["uri"]).path)).resolve()
                if path.is_relative_to(self.root):
                    found.add((path.relative_to(self.root).as_posix(), int(location["range"]["start"]["line"]) + 1))
        except (KeyError, TypeError, ValueError) as exc:
            raise ServerError(f"{self.name} gave an answer that isn't a list of places") from exc
        return found


# By workspace and suffix: the running server, or why there's none (it isn't tried again)
_servers: dict[tuple[Path, str], LanguageServer | str] = {}
# Held only to look at the tables here, never while waiting for a server
_servers_lock = threading.Lock()
# One per workspace and suffix, held while its server starts: others that want the same one wait for it
_start_locks: dict[tuple[Path, str], threading.Lock] = {}
_starting: set[LanguageServer] = set()


def _start(root: Path, suffix: str, deadline: float, stopped: Callable[[], bool] | None) -> LanguageServer:
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    language, commands = SERVERS[suffix]
    # A flow's worktree has no virtualenv of its own: the one in the checkout it came from is the project's
    origin = ORIGIN_WORKSPACE.get()
    env = project_env(root) or (project_env(Path(origin)) if origin else {})
    why = f"no language server is installed for {suffix} files"
    installed = [[program, *command[1:]] for command in commands
                 if (program := shutil.which(command[0], path=env.get("PATH")))]
    for i, argv in enumerate(installed):
        server = None
        ready = False
        now = time.monotonic()
        try:
            server = LanguageServer(argv, root, language, env)
            with _servers_lock:
                _starting.add(server)
            # One that hangs leaves the next its share of the time
            server.start(now + (deadline - now) / (len(installed) - i), stopped)
            ready = True
            return server
        except (ServerError, OSError, ValueError) as exc:
            why = f"{Path(argv[0]).name} didn't start: {exc}"
        finally:
            if server is not None:
                with _servers_lock:
                    _starting.discard(server)
                if not ready:
                    server.stop()
    raise ServerError(why)


def _server(root: Path, suffix: str, deadline: float, stopped: Callable[[], bool] | None) -> LanguageServer:
    """The workspace's server for a kind of file, started if it isn't running. Raises ServerError with why not."""
    key = (root, suffix)
    with _servers_lock:
        start_lock = _start_locks.setdefault(key, threading.Lock())
    if not _wait(lambda seconds: start_lock.acquire(timeout=seconds), deadline, stopped):
        raise ServerError("the language server is still starting")
    try:
        with _servers_lock:
            known = _servers.get(key)
            if isinstance(known, LanguageServer):
                if not known.closed:
                    _servers[key] = _servers.pop(key)      # the last used goes last
                    return known
                known = _servers[key] = f"{known.name} exited"
            if known is not None:
                raise ServerError(known)
        atexit.unregister(stop_servers)
        atexit.register(stop_servers)
        try:
            server = _start(root, suffix, deadline, stopped)
        except ServerError as exc:
            with _servers_lock:
                _servers[key] = str(exc)
            raise
        with _servers_lock:
            _servers[key] = server
            running = [k for k, s in _servers.items() if isinstance(s, LanguageServer)]
            surplus = running[:max(0, len(running) - MAX_SERVERS)]
            gone = [_servers.pop(k) for k in list(_servers) if k in surplus or not k[0].is_dir()]
        for old in gone:
            if isinstance(old, LanguageServer):
                old.stop()
        return server
    finally:
        start_lock.release()


def find_references(root: Path, suffix: str, places: list[tuple[str, int, int]], files: dict[str, tuple[int, int]],
                    stopped: Callable[[], bool] | None = None) -> tuple[str, set[tuple[str, int]], set[str]]:
    """The server's name and its answer (see LanguageServer.references). Raises ServerError with why it can't."""
    deadline = time.monotonic() + TIMEOUT
    server = _server(root, suffix, deadline, stopped)
    try:
        return server.name, *server.references(places, files, deadline, stopped)
    except ServerError:
        if server.timeouts >= 2:
            # The first time it may still have been indexing; now it's too slow for this workspace
            server.stop()
            with _servers_lock:
                _servers[(root, suffix)] = f"{server.name} is too slow here"
        raise


# What pyright leaves out when the project's settings don't say
PYRIGHT_EXCLUDE = ["**/node_modules", "**/__pycache__", "**/.*"]


def _path_pattern(pattern: str) -> str:
    """A pyright path pattern (a file or folder, with **, * and ?) as a regular expression for it and what's under it."""
    if pattern.startswith(("/", "~")) or "$" in pattern or ".." in pattern.split("/"):
        raise ValueError(f"{pattern} isn't a path in the workspace")
    parts = [part for part in pattern.split("/") if part not in ("", ".")]
    regex = ""
    for i, part in enumerate(parts):
        if part == "**":
            regex += "(?:[^/]+/)*"
        else:
            regex += re.escape(part).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
            regex += "/" if i < len(parts) - 1 else "(?:/|$)"
    return regex


def analyzed(server: str, root: Path) -> Callable[[str], bool] | None:
    """
    Which of the workspace's files a server looks for uses in: pyright only reads what the project's settings
    include, often the package without its tests. None when that can't be told (pylsp stops after some files).
    """
    if not server.startswith("pyright"):
        return None
    try:
        if (root / "pyrightconfig.json").is_file():
            settings = json.loads((root / "pyrightconfig.json").read_text(encoding="utf-8"))
        elif (root / "pyproject.toml").is_file():
            project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
            settings = project.get("tool", {}).get("pyright", {})
        else:
            settings = {}
        if "extends" in settings:
            return None
        include = re.compile("|".join(_path_pattern(p) for p in settings.get("include") or ["**"]))
        exclude = [re.compile(_path_pattern(p)) for p in settings.get("exclude", PYRIGHT_EXCLUDE)]
    except (OSError, ValueError, TypeError, AttributeError):
        return None        # comments in the JSON, or something else this doesn't read
    return lambda name: bool(include.match(name)) and not any(p.match(name) for p in exclude)


def stop_servers() -> None:
    """Stop every language server (when modulus exits), and forget which ones failed."""
    with _servers_lock:
        servers = [*_servers.values(), *_starting]
        _servers.clear()
    for server in servers:
        if isinstance(server, LanguageServer):
            server.stop()
