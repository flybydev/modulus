# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A small language server client (JSON-RPC over stdio), for the definition and references tools (a server knows which
`render` a line means, where a search only sees the word) and for the errors an edit causes (diagnostics.py). One
server per workspace and language, started the first time it's needed and stopped when it's unused for some minutes.
Every wait has a limit: the caller has something to fall back on.

A server may run code of the repository it reads. Where it has a setting against that, LANGUAGES turns it off (build
scripts, proc macros, downloads), and it runs in the same sandbox as commands. What remains: tsserver is the project's
own TypeScript with the plugins its tsconfig names, cargo and rustc run with the project's .cargo/config.toml, and the
go command runs the C compiler for cgo packages. The project's checks and tests run the same code.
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
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from code_tools.state import project_env, sandboxed


@dataclass(frozen=True)
class Language:
    """One language: its files share one server per workspace."""
    ids: dict[str, str]                 # by file suffix, the language's id in the protocol
    commands: list[list[str]]           # the servers to look for, best first
    projects: tuple[str, ...] = ()      # files that say how a project is built; without one, errors would be guesses
    section: str = ""                   # the name the server asks for its settings by
    options: dict[str, Any] = field(default_factory=dict)      # its settings, also given when it starts
    env: dict[str, str] = field(default_factory=dict)
    ignored: str = ""                   # errors that only come from what `options` turns off, as a regex

    @property
    def key(self) -> str:
        return next(iter(self.ids))


# In clangd, a header that is open with other text than on disk only counts in the files including it with this
# (hidden) option, from clangd 14: the second command is for older ones
CLANGD = ["clangd", "--background-index=false", "--clang-tidy=false"]
PYTHON = Language({".py": "python", ".pyi": "python"}, [["pyright-langserver", "--stdio"], ["pylsp"]])
TYPESCRIPT = Language(
    {".ts": "typescript", ".tsx": "typescriptreact", ".js": "javascript", ".jsx": "javascriptreact",
     ".mts": "typescript", ".cts": "typescript", ".mjs": "javascript", ".cjs": "javascript"},
    [["typescript-language-server", "--stdio"]], ("tsconfig.json", "jsconfig.json"),
    # Without the first, tsserver installs missing @types packages with npm
    options={"disableAutomaticTypingAcquisition": True, "plugins": [], "tsserver": {"useSyntaxServer": "never"}})
GO = Language({".go": "go"}, [["gopls"]], ("go.mod", "go.work"), "gopls", {"pullDiagnostics": True},
              # Neither a toolchain nor a module is downloaded
              {"GOTOOLCHAIN": "local", "GOPROXY": "off"})
RUST = Language({".rs": "rust"}, [["rust-analyzer"]], ("Cargo.toml", "rust-project.json"), "rust-analyzer",
                {"cargo": {"buildScripts": {"enable": False}}, "procMacro": {"enable": False}, "checkOnSave": False,
                 "cachePriming": {"enable": False}},
                {"CARGO_NET_OFFLINE": "true", "RUSTUP_AUTO_INSTALL": "0"}, r"(?i)proc[- _]macro|OUT_DIR")
CPP = Language({".cpp": "cpp", ".c": "c", ".h": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp"},
               [[*CLANGD, "--use-dirty-headers"], CLANGD],
               ("compile_commands.json", "build/compile_commands.json", "compile_flags.txt", ".clangd"))
LANGUAGES: dict[str, Language] = {suffix: language for language in (PYTHON, TYPESCRIPT, GO, RUST, CPP)
                                  for suffix in language.ids}
# What a client can take: servers only use what it says here
CAPABILITIES = {
    "workspace": {"configuration": True, "workspaceFolders": True},
    "window": {"workDoneProgress": True},
    "textDocument": {"publishDiagnostics": {"versionSupport": True}, "diagnostic": {"dynamicRegistration": True},
                     "hover": {"contentFormat": ["plaintext"]}},
    "experimental": {"serverStatusNotification": True},
}
# For a whole question, starting the server included
TIMEOUT = 10.0
# How long a server that just started may take to find the workspace's files. Until then it answers with nothing
INDEX_WAIT = 3.0
RETRY_DELAY = 0.3
# clangd runs without its index of the project, so it only knows the files that are open: at most this many are opened
# for one question
MAX_OPENED = 20
# What a symbol is (its type, its documentation) is an extra: the place is the answer
HOVER_WAIT = 2.0
# How long after a file was created or changed the server may still answer without it: it reads them again later
REREAD_WAIT = 30.0
# Each flow and delegated worker has a worktree of its own, and a server takes hundreds of megabytes
MAX_SERVERS = 4
# One that isn't used for this long is stopped, and started again when it's needed
IDLE_LIMIT = 300.0
# Errors a server sends without saying which text they're about are taken as the answer once it's quiet for this long
QUIET = 1.0
MESSAGE_CHARS = 300
METHOD_NOT_FOUND = -32601
# pyright's log line once it knows the workspace's files
INDEXED = re.compile(r"^(Found \d+ source files?|No source files found)")


class ServerError(Exception):
    """The language server isn't there, failed, or took too long: use the search instead."""


class TimedOut(ServerError):
    """The server didn't answer in time."""


class NotSupported(ServerError):
    """The server doesn't know this request."""


@dataclass(frozen=True)
class Problem:
    """An error in a file, at a line counted from 1."""
    line: int
    message: str
    code: str = ""


def _problem(line: object, message: object, code: object) -> Problem:
    """One error of a server's answer. What follows an empty line are notes, with paths and line numbers in them."""
    text = " ".join(str(message).split("\n\n")[0].split())
    return Problem(int(str(line)), text if len(text) <= MESSAGE_CHARS else text[:MESSAGE_CHARS] + "...",
                   "" if code is None else str(code))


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
    def __init__(self, argv: list[str], root: Path, language: Language, env: dict[str, str]):
        self.name = Path(argv[0]).name
        self.program = argv[0]
        self.root = root
        self.language = language
        self.closed = False
        self.used = time.monotonic()
        self.pulls: bool | None = None         # whether it answers textDocument/diagnostic, once it was asked
        self.settled = threading.Event()       # rust-analyzer says when it has loaded the project
        # By path, the errors it sent last: the text's version, or None when it doesn't say, when, and the errors
        self._pushed: dict[Path, tuple[int | None, float, list[Problem]]] = {}
        self._gives_versions = False
        self._news = threading.Condition()
        self._versions = itertools.count(1)    # never used twice, so an answer about earlier text can't pass for a new one
        # How many times in a row it took too long, for a question about a symbol and for a check of files: a server
        # that is too slow for one may do for the other
        self.timeouts = 0
        self.slow_checks = 0
        self.wanted = False     # a question about a symbol, which has less time, is waiting for a check to end
        self._load_awaited = False      # one question already waited all its time for the project to load
        self.fresh = True       # it has found nothing yet, so finding nothing may mean it's still indexing
        self.indexed = threading.Event()
        self._seen: dict[str, tuple[int, int]] = {}
        self._covered: set[str] = set()         # the suffixes _seen has the files of
        self._told: dict[str, float] = {}       # files created or changed since it started, and when it was told
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._waiting: dict[int, queue.Queue[dict[str, Any]]] = {}
        # Written by a thread: a server that stops reading would block the tool once the pipe is full
        self._outgoing: queue.Queue[bytes] = queue.Queue()
        self.process = subprocess.Popen(sandboxed(f"exec {shlex.join(argv)}", root), cwd=root, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                                        env={**os.environ, **env, **language.env})
        threading.Thread(target=self._write, daemon=True).start()
        threading.Thread(target=self._read, daemon=True).start()

    def start(self, deadline: float, stopped: Callable[[], bool] | None = None) -> None:
        uri = self.root.as_uri()
        self.request("initialize", {"processId": os.getpid(), "rootUri": uri, "rootPath": str(self.root),
                                    "capabilities": CAPABILITIES, "initializationOptions": self.language.options,
                                    "workspaceFolders": [{"uri": uri, "name": self.root.name}]},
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
                # What it didn't take is still in the buffer: left open, the pipe would be written to once more, by
                # whichever thread happens to drop the last reference to it
                try:
                    self.process.stdin.close()
                except (OSError, ValueError):
                    pass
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
                    result = None
                    if message["method"] == "workspace/configuration":
                        ours = self.language
                        result = [ours.options if ours.section and item.get("section") == ours.section else None
                                  for item in items or []]
                    self._send({"id": message["id"], "result": result})
                elif message["method"] == "textDocument/publishDiagnostics":
                    self._take_pushed(message["params"])
                elif message["method"] == "experimental/serverStatus":
                    if message["params"].get("quiescent"):
                        self.settled.set()
                elif message["method"] == "window/logMessage":
                    if INDEXED.match(str((message.get("params") or {}).get("message"))):
                        self.indexed.set()
        except (OSError, ValueError, AttributeError, TypeError, KeyError, ServerError):
            pass        # not the protocol: the same as a server that went away
        finally:
            self.closed = True
            with self._news:
                self._news.notify_all()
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
                        self.notify("$/cancelRequest", {"id": number})
                        raise TimedOut(f"{self.name} took too long") from None
        finally:
            self._waiting.pop(number, None)
        if answer.get("error"):
            if answer["error"].get("code") == METHOD_NOT_FOUND:
                raise NotSupported(f"{self.name} doesn't answer {method}")
            raise ServerError(f"{self.name} failed: {str(answer['error'].get('message'))[:200]}")
        return answer.get("result")

    def _path(self, uri: str) -> Path:
        return Path(unquote(urlparse(uri).path)).resolve()

    def _sync(self, files: dict[str, tuple[int, int]], suffixes: Iterable[str]) -> None:
        """
        Tell the server which files changed on disk since the last question: edits don't go through it. `files` has
        every file with one of `suffixes`; the first time a suffix is given, the server read them itself.
        """
        suffixes = set(suffixes)
        seen, known = self._seen, self._covered & suffixes
        self._covered |= suffixes
        self._seen = {**{n: s for n, s in seen.items() if Path(n).suffix.lower() not in suffixes}, **files}
        changes = [(name, 1 if name not in seen else 2) for name, stamp in files.items()
                   if seen.get(name) != stamp and Path(name).suffix.lower() in known]
        changes += [(name, 3) for name in seen if name not in files and Path(name).suffix.lower() in known]
        if changes:
            self.fresh = self.fresh or any(kind == 1 for _, kind in changes)
            now = time.monotonic()
            self._told.update({name: now for name, kind in changes if kind != 3})
            self.notify("workspace/didChangeWatchedFiles", {"changes": [
                {"uri": (self.root / name).as_uri(), "type": kind} for name, kind in changes]})

    # ---------- diagnostics ----------

    def _take_pushed(self, params: dict[str, Any]) -> None:
        problems = self._problems(params.get("diagnostics"))
        version = params.get("version")
        with self._news:
            self._gives_versions = self._gives_versions or version is not None
            self._pushed[self._path(params["uri"])] = (version, time.monotonic(), problems)
            self._news.notify_all()

    def _problems(self, items: object) -> list[Problem]:
        """The errors in a list of diagnostics of the protocol (warnings and hints aren't ours to report)."""
        if not isinstance(items, list):
            raise ServerError(f"{self.name} gave an answer that isn't a list of errors")
        try:
            return [_problem(item["range"]["start"]["line"] + 1, item["message"], item.get("code"))
                    for item in items if item.get("severity", 1) == 1]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ServerError(f"{self.name} gave an error without a place") from exc

    def documents(self, files: dict[str, tuple[int, int]], suffixes: Iterable[str], deadline: float) -> "Documents":
        """Files shown to the server with a text of ours, in a with block. See _sync for `files` and `suffixes`."""
        return Documents(self, files, suffixes, deadline)

    # ---------- questions about a symbol ----------

    @contextmanager
    def _question(self, files: dict[str, tuple[int, int]], deadline: float,
                  stopped: Callable[[], bool] | None) -> Iterator[None]:
        """The server for one question about the files as they're on disk. It goes before a check of files."""
        self.wanted = True
        try:
            if not _wait(lambda seconds: self._lock.acquire(timeout=seconds), deadline, stopped):
                raise ServerError(f"{self.name} is busy")
        finally:
            self.wanted = False
        try:
            self._sync(files, self.language.ids)
            if self.language is RUST and not self.settled.is_set():
                # Loading a large project can take minutes: only the first question waits all its time for that
                until = min(deadline, time.monotonic() + INDEX_WAIT) if self._load_awaited else deadline
                self._load_awaited = True
                if not _wait(self.settled.wait, until, stopped):
                    raise ServerError(f"{self.name} is still loading the project")
            yield
            self.timeouts = 0
        finally:
            self.used = time.monotonic()
            self._lock.release()

    @contextmanager
    def _open(self, names: Iterable[str], also: Iterable[str], deadline: float,
              stopped: Callable[[], bool] | None) -> Iterator[set[str]]:
        """
        Files open as they're on disk, only while asking: the text of an open file comes from the client, and would go
        stale. `also` are files clangd has to know for its answer. Gives those it has read.
        """
        names = set(names)
        versions: dict[str, int] = {}
        try:
            for name in [*sorted(names), *sorted(set(also) - names)[:MAX_OPENED]]:
                try:
                    text = (self.root / name).read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    if name in names:
                        raise ServerError(f"{name} couldn't be read: {exc}") from exc
                    continue
                versions[name] = next(self._versions)
                self.notify("textDocument/didOpen", {"textDocument": {
                    "uri": (self.root / name).as_uri(), "languageId": self.language.ids[Path(name).suffix.lower()],
                    "version": versions[name], "text": text}})
            yield self._await_read(versions, deadline, stopped) if versions.keys() - names else set(versions)
        finally:
            for name in versions:
                self.notify("textDocument/didClose", {"textDocument": {"uri": (self.root / name).as_uri()}})
                self._pushed.pop((self.root / name).resolve(), None)

    def _await_read(self, versions: dict[str, int], deadline: float, stopped: Callable[[], bool] | None) -> set[str]:
        """Wait, at most half the time left, until clangd has read these open files: it then sends their errors."""
        def read() -> set[str]:
            sent = {name: self._pushed.get((self.root / name).resolve()) for name in versions}
            return {name for name, news in sent.items() if news and (news[0] is None or news[0] >= versions[name])}

        def ready(seconds: float) -> bool:
            with self._news:
                return self._news.wait_for(lambda: self.closed or len(read()) == len(versions), seconds)
        now = time.monotonic()
        _wait(ready, now + (deadline - now) / 2, stopped)
        return read()

    def _at(self, place: tuple[str, int, int]) -> dict[str, Any]:
        name, line, column = place
        return {"textDocument": {"uri": (self.root / name).as_uri()}, "position": {"line": line, "character": column}}

    def _locations(self, result: Any) -> list[tuple[Path, int]]:
        """The files and lines (from 1) of an answer: a location, a list of them, or of links to them."""
        items = result if isinstance(result, list) else [result] if result else []
        try:
            places = [(item.get("targetUri") or item["uri"], item.get("targetSelectionRange") or item["range"])
                      for item in items]
            # A server may also name text that isn't a file (a class it decompiled)
            return [(self._path(uri), int(place["start"]["line"]) + 1) for uri, place in places if uri.startswith("file:")]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ServerError(f"{self.name} gave an answer that isn't a list of places") from exc

    def references(self, places: list[tuple[str, int, int]], files: dict[str, tuple[int, int]], deadline: float,
                   stopped: Callable[[], bool] | None = None, also: Iterable[str] = (),
                   ) -> tuple[set[tuple[str, int]], set[str]]:
        """
        Where the symbols at `places` (file, line and column from 0, in UTF-16 units) are used in the workspace, as
        (file, line from 1), and the files whose uses the answer may leave out: those changed moments ago, or, for
        clangd, those of `also` (the files that may use it) it didn't get to. `files` has every file of the language
        with its modification time and size.
        """
        also = set(also)
        with (self._question(files, deadline, stopped),
              self._open({name for name, _, _ in places}, also, deadline, stopped) as read):
            if self.fresh and self.name.startswith("pyright"):
                _wait(self.indexed.wait, min(deadline, time.monotonic() + INDEX_WAIT), stopped)
            retry_until = min(deadline, time.monotonic() + INDEX_WAIT)
            while True:
                found = {(path.relative_to(self.root).as_posix(), line) for place in places
                         for path, line in self._locations(self.request(
                             "textDocument/references", {**self._at(place), "context": {"includeDeclaration": False}},
                             deadline, stopped))
                         if path.is_relative_to(self.root)}
                if found:
                    self.fresh = False
                if self.language is CPP:
                    return found, also - read
                if found or not self.fresh or time.monotonic() + RETRY_DELAY >= retry_until:
                    now = time.monotonic()
                    return found, {name for name, at in self._told.items() if name in files and now - at < REREAD_WAIT}
                time.sleep(RETRY_DELAY)

    def definition(self, places: list[tuple[str, int, int]], files: dict[str, tuple[int, int]], deadline: float,
                   stopped: Callable[[], bool] | None = None, also: Iterable[str] = (),
                   ) -> tuple[list[list[tuple[Path, int]]], str]:
        """
        Where the symbol at each of `places` is defined, in the workspace or outside it, as (file, line from 1), and
        what the server says of the first one it finds (its type, its documentation). See `references` for the rest.
        """
        with (self._question(files, deadline, stopped),
              self._open({name for name, _, _ in places}, also, deadline, stopped)):
            found = [self._locations(self.request("textDocument/definition", self._at(place), deadline, stopped))
                     for place in places]
            about = ""
            if place := next((place for place, targets in zip(places, found, strict=True) if targets), None):
                try:
                    about = _hover_text(self.request("textDocument/hover", self._at(place),
                                                     min(deadline, time.monotonic() + HOVER_WAIT), stopped))
                except ServerError:
                    pass
            return found, about


def _hover_text(result: object) -> str:
    """The text of a hover answer, which has one of the protocol's three forms, without Markdown's code fences."""
    contents = result.get("contents") if isinstance(result, dict) else None
    parts = [part.get("value") if isinstance(part, dict) else part
             for part in (contents if isinstance(contents, list) else [contents])]
    text = "\n\n".join(part for part in parts if isinstance(part, str))
    return "\n".join(line for line in text.splitlines() if not line.startswith("```")).strip()


class Documents:
    """
    Files open in a server with a text of ours, whatever is on disk, and the errors it finds in them. The server is
    this caller's alone until the end of the with block, which closes the files: it then reads them from disk again.
    """
    def __init__(self, server: LanguageServer, files: dict[str, tuple[int, int]], suffixes: Iterable[str],
                 deadline: float):
        self.server, self.deadline = server, deadline
        self._files, self._suffixes = files, suffixes
        self._texts: dict[str, str] = {}
        self._shown: dict[str, tuple[int, float]] = {}      # the version of each file's text, and when it was shown
        self._stale: set[str] = set()       # shown before another file changed: only pushed again after a change

    def __enter__(self) -> "Documents":
        server = self.server
        if not _wait(lambda seconds: server._lock.acquire(timeout=seconds), self.deadline, None):
            raise ServerError(f"{server.name} is busy")
        server._sync(self._files, self._suffixes)
        return self

    def __exit__(self, kind: type[BaseException] | None, *exc: object) -> None:
        server = self.server
        if kind is None:
            server.slow_checks = 0
        elif issubclass(kind, TimedOut):
            server.slow_checks += 1
        for name in self._shown:
            server.notify("textDocument/didClose", {"textDocument": {"uri": self._uri(name)}})
            server._pushed.pop((server.root / name).resolve(), None)
        server.used = time.monotonic()
        server._lock.release()

    def _uri(self, name: str) -> str:
        return (self.server.root / name).as_uri()

    def show(self, texts: dict[str, str]) -> None:
        """Open files with these texts, or change those already open to them."""
        # A server that sends errors by itself says nothing about a text that is the same, and clangd first sends what
        # it finds with the old version of a changed header, under the new number. For a file it opens it does neither
        if not texts:
            return
        reopen = self.server.pulls is False
        for name, text in texts.items():
            version = next(self.server._versions)
            if name in self._shown and reopen:
                self.server.notify("textDocument/didClose", {"textDocument": {"uri": self._uri(name)}})
            if name in self._shown and not reopen:
                self.server.notify("textDocument/didChange", {
                    "textDocument": {"uri": self._uri(name), "version": version}, "contentChanges": [{"text": text}]})
            else:
                self.server.notify("textDocument/didOpen", {"textDocument": {
                    "uri": self._uri(name), "languageId": self.server.language.ids[Path(name).suffix.lower()],
                    "version": version, "text": text}})
            self._texts[name] = text
            self._shown[name] = (version, time.monotonic())
        self._stale = (self._stale | self._shown.keys()) - texts.keys()

    def problems(self, names: Iterable[str], until: float | None = None) -> dict[str, list[Problem]]:
        """
        The errors in these open files, with every open file as it was last shown. With `until`, files the server
        hasn't got to by then are left out, and so are the rest once a question about a symbol waits; without it,
        one that takes past the deadline is a TimedOut.
        """
        names, server = list(names), self.server
        if server.language is RUST and not _wait(server.settled.wait, self.deadline, None):
            raise TimedOut(f"{server.name} took too long to load the project")
        found = self._asked_problems(names, until) if server.pulls is not False else None
        if found is None:
            found = self._pushed_problems(names, until)
        ignored = re.compile(server.language.ignored) if server.language.ignored else None
        return {name: [p for p in problems if not (ignored and ignored.search(p.message))]
                for name, problems in found.items()}

    def _asked_problems(self, names: list[str], until: float | None) -> dict[str, list[Problem]] | None:
        """The errors a server gives when it's asked, or None when it only sends them by itself."""
        server = self.server
        ask = self._ask_tsserver if server.language is TYPESCRIPT else self._pull
        deadline = self.deadline if until is None else min(until, self.deadline)
        found = {}
        for name in names:
            if until is not None and (time.monotonic() >= until or server.wanted):
                break
            try:
                found[name] = ask(name, deadline)
            except TimedOut:
                if until is None:
                    raise
                break
            except NotSupported:
                if server.language is TYPESCRIPT:
                    raise
                server.pulls = False
                return None
            server.pulls = True
        return found

    def _pull(self, name: str, deadline: float) -> list[Problem]:
        answer = self.server.request("textDocument/diagnostic", {"textDocument": {"uri": self._uri(name)}}, deadline)
        return self.server._problems(answer.get("items") if isinstance(answer, dict) else None)

    def _pushed_problems(self, names: list[str], until: float | None) -> dict[str, list[Problem]]:
        self.show({name: self._texts[name] for name in self._stale & set(names)})
        server = self.server
        paths = {name: (server.root / name).resolve() for name in names}

        def ready() -> dict[str, list[Problem]]:
            quiet = time.monotonic() - max((at for _, at, _ in server._pushed.values()), default=0) >= QUIET
            found = {}
            for name, path in paths.items():
                version, at, problems = server._pushed.get(path, (None, 0.0, []))
                wanted, shown = self._shown[name]
                if (version is not None and version >= wanted) if server._gives_versions else (at >= shown and quiet):
                    found[name] = problems
            return found
        with server._news:
            while len(found := ready()) < len(paths):
                if until is not None and (time.monotonic() >= until or server.wanted):
                    break
                if server.closed:
                    raise ServerError(f"{server.name} exited")
                if time.monotonic() >= self.deadline:
                    raise TimedOut(f"{server.name} took too long")
                server._news.wait(max(0.01, min(0.2, self.deadline - time.monotonic())))
            return found

    def _ask_tsserver(self, name: str, deadline: float) -> list[Problem]:
        """
        typescript-language-server sends errors in parts, without the version of the text, so tsserver is asked
        through it. A file no tsconfig or jsconfig includes would be judged by settings that aren't the project's.
        """
        def ask(command: str, **more: object) -> Any:
            answer = self.server.request("workspace/executeCommand", {
                "command": "typescript.tsserverRequest",
                "arguments": [command, {"file": str(self.server.root / name), **more}, {}]}, deadline)
            return answer.get("body") if isinstance(answer, dict) and "body" in answer else answer
        info = ask("projectInfo", needFileNameList=False)
        config = str(info.get("configFileName")) if isinstance(info, dict) else ""
        if not config.endswith(".json"):
            return []
        try:
            return [_problem(item["start"]["line"], item["text"], item.get("code"))
                    for command in ("syntacticDiagnosticsSync", "semanticDiagnosticsSync")
                    for item in ask(command) if item.get("category", "error") == "error"]
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ServerError(f"{self.server.name} gave an answer that isn't a list of errors") from exc


# By workspace and the language's key: the running server, or why there's none (it isn't tried again)
_servers: dict[tuple[Path, str], LanguageServer | str] = {}
# Held only to look at the tables here, never while waiting for a server
_servers_lock = threading.Lock()
# One per workspace and suffix, held while its server starts: others that want the same one wait for it
_start_locks: dict[tuple[Path, str], threading.Lock] = {}
_starting: set[LanguageServer] = set()
# Wakes the thread that stops unused servers, to look again when the next one is due
_started = threading.Event()
_idle_thread: threading.Thread | None = None


def server_env(root: Path) -> dict[str, str]:
    """The project's environment for its server. A flow's worktree has no virtualenv of its own: the one in the
    checkout it came from is the project's."""
    from modulus.core.resources.agent import ORIGIN_WORKSPACE

    origin = ORIGIN_WORKSPACE.get()
    return project_env(root) or (project_env(Path(origin)) if origin else {})


def installed_servers(root: Path, suffix: str) -> list[list[str]]:
    """The command lines of the installed servers for a kind of file, best first."""
    path = server_env(root).get("PATH")
    return [[program, *command[1:]] for command in LANGUAGES[suffix].commands
            if (program := shutil.which(command[0], path=path))]


def _stop_unused() -> None:
    """Stop servers that weren't used for IDLE_LIMIT, until none runs."""
    global _idle_thread
    while True:
        _started.clear()
        due = []
        with _servers_lock:
            running = {k: s for k, s in _servers.items() if isinstance(s, LanguageServer)}
            if not running and not _starting:
                _idle_thread = None
                return
            for key, server in running.items():
                if time.monotonic() - server.used >= IDLE_LIMIT and server._lock.acquire(blocking=False):
                    # Its lock stays taken: whoever got it just now sees it exited, and nobody can use it
                    due.append(_servers.pop(key))
            left = [server.used + IDLE_LIMIT - time.monotonic() for server in running.values() if server not in due]
        for server in due:
            if isinstance(server, LanguageServer):
                server.stop()
                server._lock.release()
        _started.wait(max(0.05, min(left, default=IDLE_LIMIT)))


def _start(root: Path, suffix: str, deadline: float, stopped: Callable[[], bool] | None) -> LanguageServer:
    language = LANGUAGES[suffix]
    env = server_env(root)
    why = f"no language server is installed for {suffix} files"
    installed = installed_servers(root, suffix)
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
    global _idle_thread
    key = (root, LANGUAGES[suffix].key)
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
                    known.used = time.monotonic()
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
            # Those at work go last, and the new one isn't among them
            others = sorted((s._lock.locked(), i, k) for i, (k, s) in enumerate(_servers.items())
                            if isinstance(s, LanguageServer) and s is not server)
            surplus = [k for _, _, k in others[:max(0, len(others) + 1 - MAX_SERVERS)]]
            gone = [_servers.pop(k) for k in list(_servers) if k in surplus or not k[0].is_dir()]
            if _idle_thread is None:
                _idle_thread = threading.Thread(target=_stop_unused, daemon=True)
                _idle_thread.start()
            _started.set()
        for old in gone:
            if isinstance(old, LanguageServer):
                old.stop()
        return server
    finally:
        start_lock.release()


def find_references(root: Path, suffix: str, places: list[tuple[str, int, int]], files: dict[str, tuple[int, int]],
                    stopped: Callable[[], bool] | None = None, also: Iterable[str] = (), until: float | None = None,
                    ) -> tuple[str, set[tuple[str, int]], set[str]]:
    """The server's name and its answer (see LanguageServer.references), by `until` when several questions share one
    limit. Raises ServerError with why it can't."""
    deadline = time.monotonic() + TIMEOUT if until is None else until
    server = _server(root, suffix, deadline, stopped)
    with _counting_timeouts(server):
        return server.name, *server.references(places, files, deadline, stopped, also)


def find_definition(root: Path, suffix: str, places: list[tuple[str, int, int]], files: dict[str, tuple[int, int]],
                    stopped: Callable[[], bool] | None = None, also: Iterable[str] = (),
                    ) -> tuple[str, list[list[tuple[Path, int]]], str]:
    """The server's name and its answer (see LanguageServer.definition). Raises ServerError with why it can't."""
    deadline = time.monotonic() + TIMEOUT
    server = _server(root, suffix, deadline, stopped)
    with _counting_timeouts(server):
        return server.name, *server.definition(places, files, deadline, stopped, also)


@contextmanager
def _counting_timeouts(server: LanguageServer) -> Iterator[None]:
    """Give up on a server that takes too long for the second time in a row."""
    try:
        yield
    except TimedOut:
        server.timeouts += 1
        if server.timeouts >= 2:
            # The first time it may still have been indexing; now it's too slow for this workspace
            _give_up(server)
        raise


def _give_up(server: LanguageServer) -> None:
    """Stop a server, and don't start it again in this workspace."""
    server.stop()
    with _servers_lock:
        key = (server.root, server.language.key)
        if _servers.get(key) is server:
            _servers[key] = f"{server.name} is too slow here"


def is_running(root: Path, key: str) -> bool:
    """Whether the workspace's server for a language (by its key) is running, so that a question to it is quick."""
    with _servers_lock:
        server = _servers.get((root, key))
        return isinstance(server, LanguageServer) and not server.closed


def open_documents(root: Path, suffix: str, files: dict[str, tuple[int, int]], suffixes: Iterable[str],
                   deadline: float) -> Documents:
    """
    The workspace's server for a kind of file, to show files to and ask for errors (see LanguageServer.documents).
    """
    server = _server(root, suffix, deadline, None)
    if server.slow_checks >= 2:
        # It goes on for questions about symbols, and is stopped when there are none
        raise ServerError(f"{server.name} is too slow here")
    return server.documents(files, suffixes, deadline)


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
