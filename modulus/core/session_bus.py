# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Local Unix-socket session bus for interactive terminal chats.

Each interactive terminal chat listens on ``<MODULUS_HOME>/.modulus/live/<session_id>.sock``
(folder 0700, socket 0600) and writes a small ``<session_id>.json`` registry entry next to it.
Other local sessions can discover live chats and send one-line JSON messages without typing
into a terminal pane.

A client can also attach (``{"attach": true}``): it gets one snapshot line (session id, folder, tasks,
the focused task's recent transcript as ANSI text), then a live stream of JSON lines: ``event``
messages carry the same progress events the terminal chat, chat page and traces use, ``tasks``
messages the task list, ``line`` messages what a task prints (``agent_line`` what only one agent's
own view shows), and ``agents`` messages the entries of a task's agents bar. Each client has a bounded
queue, so one that can't keep up is dropped instead of slowing the session. Attaching is read-only and
detaching never affects the session.

docs/protocol.md is the spec of all of this; its version and message types are in modulus/core/protocol.py.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import hashlib
import json
import os
import queue
import re
import secrets
import select
import socket
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from modulus.core import protocol
from modulus.core.process import started_at

MAX_MESSAGE_BYTES = 32 * 1024
_MAX_UNIX_PATH_BYTES = 100  # macOS sun_path limit is 104 bytes including NUL
_ACCEPT_POLL_SECONDS = 0.2
# Connections that wait for a busy session to take them; macOS refuses the next one, and allows no more than 128
_BACKLOG = 128
# How far apart in seconds the clocks may be that say when a process, a session and its socket started
_START_SLACK = 5.0
_CLIENT_TIMEOUT_SECONDS = 5.0
# How long a viewer's connection stays open after a send to it failed, for the messages it had already sent
_DRAIN_SECONDS = 1.0
_MAYBE_SENT = "the message may have been delivered, so check `modulus events` before sending it again"
# How long to wait for a session to say how a message stands, before its file is read instead
_STATUS_SECONDS = 2.0
# What the attach stream sends: a line above this is skipped, and a client reads up to it
MAX_STREAM_BYTES = 1024 * 1024
ATTACH_QUEUE_SIZE = 512
# The most lines of a background shell's output one request gives
MAX_OUTPUT_LINES = 200
# The parts of the snapshot that are the transcripts, drawn for people: a program reads the events instead
TRANSCRIPT_KEYS = frozenset({"transcript", "transcripts", "line_agents", "agent_lines", "cut"})
_CLOSE = object()

_session_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "modulus_session_context",
    default=None,
)


def current_session_context() -> dict[str, Any] | None:
    """
    Return the active chat's session metadata, or None: session_id (its address), task_id, folder, and conversation, the
    id of the conversation held there now (addresses.py says which is for what).
    """
    return _session_context.get()


@contextlib.contextmanager
def with_session_context(session_id: str, task_id: int, folder: str, conversation: str = "") -> Iterator[None]:
    """Bind the active chat's session metadata for tools running in this task."""
    token = _session_context.set({"session_id": session_id, "task_id": task_id, "folder": folder,
                                  "conversation": conversation or session_id})
    try:
        yield
    finally:
        _session_context.reset(token)


def current_conversation() -> str:
    """The conversation of the chat whose request is running here, for what is kept per conversation; "" outside one."""
    context = current_session_context() or {}
    return str(context.get("conversation") or context.get("session_id") or "")


# In the environment of the commands a session's agents run: the id of that session
SESSION_ENV = "MODULUS_SESSION"


def session_env() -> dict[str, str]:
    """What tells a command which session's agent runs it (SESSION_ENV), or {} outside a session."""
    session_id = str((current_session_context() or {}).get("session_id") or "")
    return {SESSION_ENV: session_id} if session_id else {}


def agent_session() -> str:
    """The session whose agent runs this code, as its tool or in a command it started; "" when it's a person's."""
    return str((current_session_context() or {}).get("session_id") or os.environ.get(SESSION_ENV) or "")


def _short_socket_dir() -> Path:
    """Return a short per-user directory for AF_UNIX sockets when live_dir() is too long."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path("/tmp") / f"modulus-{uid}"


def _ensure_secure_dir(path: Path) -> None:
    """Create ``path`` with 0700 permissions and verify it is a real directory owned by this user."""
    uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise OSError(f"refusing to use symlink socket directory: {path}")
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(f"socket directory path is not a directory: {path}")
    if uid is not None and st.st_uid != uid:
        raise OSError(f"socket directory not owned by current user: {path}")
    os.chmod(path, 0o700)


def live_dir(home: Path | None = None) -> Path:
    """Return ``<home>/.modulus/live`` (defaulting to ``$MODULUS_HOME`` or ``~/.modulus``)."""
    base = home if home is not None else Path(os.environ.get("MODULUS_HOME") or (Path.home() / ".modulus"))
    return base / ".modulus" / "live"


def format_session_message(from_info: dict[str, Any] | None, text: str) -> str:
    """Prefix a received inter-session message so it is clearly marked as external data."""
    sender = from_info if isinstance(from_info, dict) else {}
    raw_session = sender.get("session")
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(raw_session))[:8] if raw_session else ""
    short_id = cleaned or "unknown"
    raw_task = sender.get("task")
    if isinstance(raw_task, int) and not isinstance(raw_task, bool) and raw_task > 0:
        prefix = f"[from session {short_id} task #{raw_task}]"
    else:
        prefix = f"[from session {short_id}]"
    return f"{prefix} {text}"


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def owner_gone(entry: dict[str, Any]) -> bool:
    """
    Whether the process that wrote a registry entry has ended, also when another one has its pid by now: that one started
    after the entry's session did.
    """
    pid, began = entry.get("pid"), entry.get("started_at")
    if not isinstance(pid, int) or not _pid_alive(pid):
        return True
    if not isinstance(began, int | float) or not began:
        return False
    started = started_at(pid)
    return started is not None and started > began + _START_SLACK


def session_alive(entry: dict[str, Any], sock_path: Path | None = None) -> bool:
    """
    Whether the session of a registry entry is running. One that's too busy to take connections counts: macOS refuses
    those as if nobody listened, so then its process decides. Without a socket file, it closed.
    """
    if not _pid_alive(entry.get("pid") or 0):
        return False
    answers = _connects(sock_path or Path(str(entry.get("socket") or "")))
    if answers is None:
        return bool(entry.get("started_at")) and not owner_gone(entry)
    return answers


def _socket_alive(sock_path: Path) -> bool:
    return bool(_connects(sock_path))


def _connects(sock_path: Path, timeout: float = 0.5) -> bool | None:
    """Whether someone listens on a socket: False when it isn't there, None when it refuses (no one, or too busy)."""
    if not sock_path.is_socket():
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        return True
    except (TimeoutError, BlockingIOError):
        return True         # what Linux says while its queue is full
    except FileNotFoundError:
        return False
    except OSError:
        return None
    finally:
        try:
            s.close()
        except OSError:
            pass


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _read_json_line(conn: socket.socket, max_bytes: int = MAX_MESSAGE_BYTES) -> tuple[bytes | None, str | None]:
    """Read one newline-terminated line up to ``max_bytes``. Returns ``(data, error)``."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = conn.recv(4096)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            piece = chunk[:nl]
            total += len(piece)
            if total > max_bytes:
                return None, f"message too large (max {max_bytes} bytes)"
            chunks.append(piece)
            break
        total += len(chunk)
        if total > max_bytes:
            return None, f"message too large (max {max_bytes} bytes)"
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data.strip():
        return None, "empty message"
    return data, None


def _request_type(req: dict[str, Any]) -> Any:
    """The type a one-line request names. One from Modulus 0.59 or earlier names none, and its fields tell."""
    if req.get("type") is not None:
        return req["type"]
    return "attach" if req.get("attach") is True else "output" if "output" in req else "message"


def _send_json_line(conn: socket.socket, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    try:
        conn.sendall(raw)
    except OSError:
        pass


class _AttachClient:
    def __init__(self, size: int) -> None:
        self.queue: queue.Queue[Any] = queue.Queue(maxsize=size)
        self.dropped = False
        self.done = threading.Event()
        self.gone = threading.Event()
        # A send failed: the reader takes what had arrived by then, and stops
        self.leaving = threading.Event()


class SessionBusServer:
    """Unix-socket listener and registry entry for one interactive terminal chat."""

    def __init__(
        self,
        *,
        session_id: str,
        deployment: str,
        folder: str,
        on_message: Callable[..., int | dict[str, Any]],
        tasks: list[dict[str, Any]] | None = None,
        home: Path | None = None,
        max_bytes: int = MAX_MESSAGE_BYTES,
        snapshot: Callable[[], dict[str, Any]] | None = None,
        attach_queue_size: int = ATTACH_QUEUE_SIZE,
        on_input: Callable[..., dict[str, Any] | None] | None = None,
        on_answer: Callable[..., bool] | None = None,
        on_stop: Callable[[int, str, str], str] | None = None,
        on_output: Callable[[int, str, int], str] | None = None,
        reports_to: str | None = None,
        keeps: bool = False,
        on_withdraw: Callable[[str, str], dict[str, Any]] | None = None,
        conversation: str = "",
        was: list[str] | None = None,
        name: str = "",
    ) -> None:
        self.reports_to = reports_to
        self.conversation, self.was, self.name = conversation or session_id, list(was or []), name
        self._on_withdraw = on_withdraw
        # `on_message` and `on_input` take an `id` and a `priority`, and keep what they're given (modulus/core/messages.py)
        self._keeps = keeps
        self._home = home
        self._on_input = on_input
        self._on_answer = on_answer
        self._on_stop = on_stop
        self._on_output = on_output
        self._snapshot = snapshot
        self._attach_queue_size = attach_queue_size
        self._clients: list[_AttachClient] = []
        self._clients_lock = threading.Lock()
        self.session_id = session_id
        self.deployment = deployment
        self.folder = folder
        self.on_message = on_message
        self._tasks: list[dict[str, Any]] = list(tasks or [])
        self._merging = 0
        self._dir = live_dir(home)
        default_sock = self._dir / f"{session_id}.sock"
        self._use_short_dir = len(str(default_sock).encode("utf-8")) > _MAX_UNIX_PATH_BYTES
        # Every home's sockets share the short folder, so the name says which home: a session with the same id in another
        # one would replace this socket, and remove it when it ends
        home_key = hashlib.sha256(os.fsencode(self._dir.absolute())).hexdigest()[:8]
        self.socket_path = (_short_socket_dir() / f"{session_id}-{home_key}.sock") if self._use_short_dir else default_sock
        self.registry_path = self._dir / f"{session_id}.json"
        self.max_bytes = max_bytes
        self.started_at = time.time()
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _entry_dict(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "session_id": self.session_id,
            "conversation": self.conversation,
            **({"was": self.was} if self.was else {}),
            **({"name": self.name} if self.name else {}),
            **protocol.spoken(self._keeps),
            "deployment": self.deployment,
            "folder": self.folder,
            "pid": os.getpid(),
            "started_at": self.started_at,
            "tasks": list(self._tasks),
            "merging": self._merging,
            "socket": str(self.socket_path),
        }
        rex_block = os.environ.get("REX_BLOCK")
        if rex_block:
            entry["rex_block"] = rex_block
        if self.reports_to:
            entry["reports_to"] = self.reports_to
        return entry

    def _write_registry(self) -> None:
        tmp = self._dir / f".{self.session_id}.{os.getpid()}.tmp"
        data = json.dumps(self._entry_dict(), indent=2) + "\n"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data.encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.registry_path)

    def update_tasks(self, tasks: list[dict[str, Any]], merging: int = 0) -> None:
        """Write what the session's tasks are doing, and how many merges it has queued or going, when that changed."""
        with self._lock:
            if self._sock is not None and not self._stop.is_set() and not self.socket_path.exists():
                # A session on 0.59 or earlier took this one for gone while it was busy, and removed its files
                try:
                    before, self._sock = self._sock, self._listen()
                    before.close()
                except OSError:
                    pass
            if (tasks, merging) == (self._tasks, self._merging) and self.registry_path.exists():
                return
            self._tasks, self._merging = list(tasks), merging
            if self._sock is not None and not self._stop.is_set():
                try:
                    self._write_registry()
                except OSError:
                    pass

    def turned_to(self, conversation: str, was: list[str]) -> None:
        """The chat holds another conversation now, at the same address: attached clients stay, and are told."""
        with self._lock:
            self.conversation, self.was = conversation, list(was)
            if self._sock is not None and not self._stop.is_set():
                with contextlib.suppress(OSError):
                    self._write_registry()
        self.publish({"type": "conversation", "conversation": conversation})

    def _listen(self) -> socket.socket:
        _unlink_quiet(self.socket_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            sock.listen(_BACKLOG)
            sock.settimeout(_ACCEPT_POLL_SECONDS)
        except Exception:
            sock.close()
            _unlink_quiet(self.socket_path)
            raise
        return sock

    def start(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        if self._use_short_dir:
            _ensure_secure_dir(self.socket_path.parent)
        sock = self._listen()
        try:
            self._sock = sock
            self._write_registry()
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            _unlink_quiet(self.socket_path)
            _unlink_quiet(self.registry_path)
            self._sock = None
            raise
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._serve,
            name=f"session-bus-{self.session_id[:8]}",
            daemon=True,
        )
        self._thread.start()

    def publish(self, message: dict[str, Any]) -> None:
        """Send a message to every attached client. Never blocks: a client whose queue is full is dropped."""
        with self._clients_lock:
            clients = list(self._clients)
        if not clients:
            return
        try:
            raw = (json.dumps(message, default=str) + "\n").encode("utf-8")
        except (TypeError, ValueError):
            return
        if len(raw) > MAX_STREAM_BYTES:
            return
        for client in clients:
            try:
                client.queue.put_nowait(raw)
            except queue.Full:
                client.dropped = True
                with self._clients_lock:
                    if client in self._clients:
                        self._clients.remove(client)

    @property
    def attached(self) -> int:
        with self._clients_lock:
            return len(self._clients)

    def _read_client(self, conn: socket.socket, client: _AttachClient) -> None:
        """Interactive attach: handle `input`, `answer` and `stop` lines from the viewer until it leaves."""
        def send(reply: dict[str, Any]) -> None:
            with contextlib.suppress(queue.Full):
                client.queue.put_nowait((json.dumps(reply) + "\n").encode("utf-8"))

        buf = b""
        while not self._stop.is_set() and not client.done.is_set():
            leaving = client.leaving.is_set()
            try:
                readable, _, _ = select.select([conn], [], [], 0 if leaving else 0.25)
                if not readable:
                    if leaving:
                        break
                    continue
                chunk = conn.recv(65536)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            buf += chunk
            if len(buf) > self.max_bytes * 2:
                break
            while b"\n" in buf:
                line, _, buf = buf.partition(b"\n")
                reply = self._handle_attach_request(line, send)
                if reply is not None:
                    send(reply)
        client.gone.set()

    def _handle_attach_request(self, line: bytes, later: Callable[[dict[str, Any]], None]) -> dict[str, Any] | None:
        """The reply, or None without one; one that takes a while goes to `later`."""
        try:
            req = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {"type": "error", "error": "invalid JSON"}
        if not isinstance(req, dict):
            return {"type": "error", "error": "request must be a JSON object"}

        def refused(error: str) -> dict[str, Any]:
            return {"type": "error", "error": error, **({"ack": req["ack"]} if req.get("ack") else {})}

        kind = req.get("type")
        if kind not in protocol.ATTACH_REQUESTS:
            return refused(protocol.unknown("request", kind))
        if kind == "stop":
            return self._handle_stop(req, later)
        text = req.get("text")
        if not isinstance(text, str):
            return refused("text must be a string")
        sender = {"sender": str(req["from_session"])} if req.get("from_session") else {}
        try:
            if kind == "input":
                task = req.get("task")
                if not isinstance(task, int) or isinstance(task, bool) or self._on_input is None:
                    return refused("invalid input request")
                done = self._on_input(task, text, **sender, **self._message_fields(req), **self._brief(req))
                if not req.get("ack"):
                    return None
                return {"type": "input_result", "ack": req["ack"], "task": task, "accepted": True, **(done or {})}
            qid = req.get("id")
            if not isinstance(qid, str) or self._on_answer is None:
                return refused("invalid answer request")
            return {"type": "answer_result", "id": qid, "accepted": bool(self._on_answer(qid, text, **sender))}
        except Exception as exc:
            return refused(str(exc))

    def _handle_stop(self, req: dict[str, Any], later: Callable[[dict[str, Any]], None]) -> dict[str, Any] | None:
        task, what, id = req.get("task"), req.get("kind"), req.get("id")
        if (not isinstance(task, int) or isinstance(task, bool) or what not in ("shell", "monitor")
                or not isinstance(id, str) or self._on_stop is None):
            return {"type": "error", "error": "invalid stop request"}
        on_stop = self._on_stop

        def run() -> None:
            try:
                result = on_stop(task, what, id)
            except Exception as exc:
                result = f"could not stop {id}: {exc}"
            later({"type": "stop_result", "task": task, "kind": what, "id": id, "result": result})

        # A command that ignores the first signal takes seconds, and the client's messages and answers must not wait
        threading.Thread(target=run, name=f"attach-stop-{id}", daemon=True).start()
        return None

    def _brief(self, req: dict[str, Any]) -> dict[str, Any]:
        """The brief an `input` came with. ValueError for a session that couldn't keep it."""
        if req.get("brief") is None:
            return {}
        if not self._keeps:
            raise ValueError("this session keeps no messages, so it can't take a brief")
        return {"brief": req["brief"]}

    def _message_fields(self, req: dict[str, Any]) -> dict[str, str]:
        """The id and priority a message came with, for a session that keeps its messages. ValueError when one can't be."""
        from modulus.core.messages import PRIORITIES, valid_id

        given = {key: req[key] for key in ("id", "priority") if req.get(key) is not None} if self._keeps else {}
        if "id" in given and not valid_id(given["id"]):
            raise ValueError(f"invalid message id: {str(given['id'])[:80]!r}")
        if "priority" in given and given["priority"] not in PRIORITIES:
            raise ValueError(f"invalid priority: {str(given['priority'])[:80]!r}. It's one of {', '.join(PRIORITIES)}")
        return given

    def _withdraw(self, message_id: Any, sender: Any) -> dict[str, Any]:
        from modulus.core import messages

        if not messages.valid_id(message_id):
            return {"ok": False, "error": f"invalid message id: {str(message_id)[:80]!r}"}
        who = str(sender.get("session") or "") if isinstance(sender, dict) else ""
        try:
            stands = (self._on_withdraw(message_id, who) if self._on_withdraw is not None else
                      messages.withdraw(self.session_id, message_id, who, self._home))
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, **stands}

    def _message_status(self, message_id: Any) -> dict[str, Any]:
        from modulus.core import messages

        if not messages.valid_id(message_id):
            return {"ok": False, "error": f"invalid message id: {str(message_id)[:80]!r}"}
        try:
            return {"ok": True, **messages.status(self.session_id, message_id, self._home)}
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    def _handle_output(self, asked: Any) -> dict[str, Any]:
        task, shell, lines = (asked.get(k) for k in ("task", "shell", "lines")) if isinstance(asked, dict) else (None,) * 3
        if (type(task) is not int or not isinstance(shell, str) or type(lines) is not int     # a bool is an int too
                or self._on_output is None):
            return {"ok": False, "error": "invalid output request"}
        try:
            return {"ok": True, "output": self._on_output(task, shell, min(max(lines, 1), MAX_OUTPUT_LINES))}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _serve_attach(self, conn: socket.socket, interactive: bool = False) -> None:
        client = _AttachClient(self._attach_queue_size)
        # Subscribe before the snapshot so nothing between the two is lost
        with self._clients_lock:
            self._clients.append(client)
        try:
            snap: dict[str, Any] = {}
            if self._snapshot is not None:
                try:
                    snap = self._snapshot()
                except Exception as exc:
                    _send_json_line(conn, {"ok": False, "error": f"snapshot failed: {exc}"})
                    return
            snap = {"ok": True, "type": "snapshot", "session_id": self.session_id, "conversation": self.conversation,
                    **({"name": self.name} if self.name else {}), **protocol.spoken(self._keeps),
                    "folder": self.folder,
                    "deployment": self.deployment, **({"reports_to": self.reports_to} if self.reports_to else {}),
                    **snap}
            if not self._send(conn, (json.dumps(snap, default=str) + "\n").encode("utf-8")):
                return
            conn.settimeout(_CLIENT_TIMEOUT_SECONDS)
            if interactive:
                threading.Thread(target=self._read_client, args=(conn, client), daemon=True,
                                 name=f"attach-read-{self.session_id[:8]}").start()
            while True:
                if client.dropped:
                    if not self._send(conn, self._closed("dropped: this client could not keep up")) and interactive:
                        self._drain(client)
                    return
                try:
                    item = client.queue.get(timeout=0.25)
                except queue.Empty:
                    # A detached client is noticed here, so idle ones don't linger
                    if client.gone.is_set() if interactive else self._peer_gone(conn):
                        return
                    if self._stop.is_set():
                        self._send(conn, self._closed("the session ended"))
                        return
                    continue
                if item is _CLOSE:
                    self._send(conn, self._closed("the session ended"))
                    return
                if not self._send(conn, item):
                    if interactive:
                        self._drain(client)
                    return
        finally:
            with self._clients_lock:
                if client in self._clients:
                    self._clients.remove(client)
            client.done.set()

    @staticmethod
    def _drain(client: _AttachClient) -> None:
        """
        Let the reader handle what a viewer sent before a send to it failed: one that sends a message and leaves would
        lose it if the connection closed first. Only for a moment, as the viewer may be there still and not reading.
        """
        client.leaving.set()
        client.gone.wait(_DRAIN_SECONDS)

    @staticmethod
    def _peer_gone(conn: socket.socket) -> bool:
        try:
            readable, _, _ = select.select([conn], [], [], 0)
            if not readable:
                return False
            # Attach is read-only: anything the client sends is ignored, EOF means it left
            return conn.recv(4096) == b""
        except (OSError, ValueError):
            return True

    @staticmethod
    def _closed(message: str) -> bytes:
        return (json.dumps({"type": "closed", "message": message}) + "\n").encode("utf-8")

    @staticmethod
    def _send(conn: socket.socket, raw: bytes) -> bool:
        try:
            conn.sendall(raw)
            return True
        except OSError:
            return False

    def stop(self) -> None:
        with self._clients_lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.queue.put_nowait(_CLOSE)
            except queue.Full:
                client.dropped = True
        for client in clients:
            client.done.wait(timeout=1.0)
        # Not while update_tasks makes the socket again
        with self._lock:
            self._stop.set()
            sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        _unlink_quiet(self.socket_path)
        _unlink_quiet(self.registry_path)

    def _serve(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                break
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError as exc:
                if self._sock is not sock and not self._stop.is_set():
                    continue        # it was made again
                if self._stop.is_set() or exc.errno in (errno.EBADF, errno.EINVAL):
                    break
                continue
            threading.Thread(
                target=self._handle_client,
                args=(conn,),
                name=f"session-bus-req-{self.session_id[:8]}",
                daemon=True,
            ).start()

    def _handle_client(self, conn: socket.socket) -> None:
        conn.settimeout(_CLIENT_TIMEOUT_SECONDS)
        try:
            raw, err = _read_json_line(conn, max_bytes=self.max_bytes)
            if err is not None:
                _send_json_line(conn, {"ok": False, "error": err})
                return
            assert raw is not None
            try:
                req = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                _send_json_line(conn, {"ok": False, "error": f"invalid JSON: {exc}"})
                return
            if not isinstance(req, dict):
                _send_json_line(conn, {"ok": False, "error": "request must be a JSON object"})
                return
            kind = _request_type(req)
            if kind not in protocol.REQUESTS:
                # Also with a text: what a later version means by it isn't a message
                _send_json_line(conn, {"ok": False, "error": protocol.unknown("request", kind)})
                return
            if kind == "attach":
                self._serve_attach(conn, interactive=req.get("interactive") is True)
                return
            if kind == "output":
                _send_json_line(conn, self._handle_output(req.get("output")))
                return
            if kind == "message_status":
                _send_json_line(conn, self._message_status(req.get("id")))
                return
            if kind == "withdraw":
                _send_json_line(conn, self._withdraw(req.get("id"), req.get("from")))
                return
            to_task = req.get("to_task")
            if to_task is not None and (not isinstance(to_task, int) or isinstance(to_task, bool) or to_task < 1):
                _send_json_line(conn, {"ok": False, "error": f"invalid to_task: {to_task!r}"})
                return
            text = req.get("text")
            if not isinstance(text, str) or not text.strip():
                _send_json_line(conn, {"ok": False, "error": "text must be a non-empty string"})
                return
            sender = req.get("from")
            if sender is not None and not isinstance(sender, dict):
                _send_json_line(conn, {"ok": False, "error": "'from' must be an object"})
                return
            try:
                taken = self.on_message(to_task, sender, text, **self._message_fields(req))
            except Exception as exc:
                _send_json_line(conn, {"ok": False, "error": str(exc)})
                return
            _send_json_line(conn, {"ok": True, **(taken if isinstance(taken, dict) else {"task": taken})})
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def list_live_sessions(home: Path | None = None) -> list[dict[str, Any]]:
    """Return live session registry entries, removing stale entries whose pid or socket is gone."""
    directory = live_dir(home)
    if not directory.is_dir():
        return []
    live: list[dict[str, Any]] = []
    seen_socks: set[Path] = set()
    for path in sorted(directory.glob("*.json")):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _unlink_quiet(path)
            continue
        if not isinstance(entry, dict):
            _unlink_quiet(path)
            continue
        sid = str(entry.get("session_id") or path.stem)
        sock_path = Path(entry.get("socket") or (directory / f"{sid}.sock"))
        if not session_alive(entry, sock_path):
            # What it was doing is only in this entry. Imported here: reports builds on this module
            from modulus.core.reports import tell_if_died
            if tell_if_died(entry, home):
                _unlink_quiet(path)
            _unlink_quiet(sock_path)
            continue
        seen_socks.add(sock_path)
        live.append(entry)
    for sock_path in directory.glob("*.sock"):
        if sock_path not in seen_socks and not _socket_alive(sock_path) and not _just_made(sock_path):
            _unlink_quiet(sock_path)
    live.sort(key=lambda e: float(e.get("started_at") or 0.0))
    return live


def _just_made(sock_path: Path) -> bool:
    """Whether a socket may be that of a session that is starting, and has no registry entry yet."""
    try:
        return time.time() - sock_path.lstat().st_mtime < _START_SLACK
    except OSError:
        return False


class Coordinator(NamedTuple):
    """The session another one reports to, and whether it's running now."""

    session_id: str
    live: bool


def _registry_entry(session_id: str, home: Path | None = None) -> dict[str, Any]:
    """A session's registry entry as it was last written, or {} without one."""
    try:
        entry = json.loads((live_dir(home) / f"{session_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return entry if isinstance(entry, dict) else {}


def coordinator_of(session_id: str | None = None, home: Path | None = None) -> Coordinator | None:
    """
    The session that `session_id` reports to (`modulus --reports-to`), or None when it reports to none.

    Without `session_id`, the one whose request is running here (current_session_context); a thread of its own has no
    such context, so it passes the id. The asking session must be live, since the link is read from its registry
    entry. `live` is whether the coordinator answers on its socket now: one that was closed can come back with the
    same id (`--resume`), so False means "not now", and the link stays.
    """
    session_id = session_id or str((current_session_context() or {}).get("session_id") or "")
    link = str(_registry_entry(session_id, home).get("reports_to") or "") if session_id else ""
    if not link:
        return None
    return Coordinator(link, session_alive(_registry_entry(link, home)))


def workers_of(session_id: str | None = None, home: Path | None = None) -> list[dict[str, Any]]:
    """
    The registry entries of the live sessions that report to `session_id` (without it, the session whose request is
    running here), oldest first. Read from the workers' own entries, so it holds after the coordinator restarts.
    """
    session_id = session_id or str((current_session_context() or {}).get("session_id") or "")
    return [e for e in list_live_sessions(home) if session_id and e.get("reports_to") == session_id]


def _resolve_socket_path(session_id: str, home: Path | None = None) -> Path:
    """Resolve a live session's socket path from its registry entry, falling back to live_dir()."""
    base = live_dir(home)
    reg_path = base / f"{session_id}.json"
    if reg_path.exists():
        try:
            entry = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(entry, dict):
                sock = entry.get("socket")
                if isinstance(sock, str) and sock.strip():
                    return Path(sock)
        except (OSError, ValueError):
            pass
    return base / f"{session_id}.sock"


def send_session_message(
    session_id: str,
    text: str,
    *,
    to_task: int | None = None,
    from_info: dict[str, Any] | None = None,
    home: Path | None = None,
    timeout: float = _CLIENT_TIMEOUT_SECONDS,
    id: str = "",
    priority: str = "",
) -> dict[str, Any]:
    """
    Send a JSON-line message to a live session's Unix socket and return the JSON response. One with an `id` in it comes
    from a session that keeps the message until it's handled; `id` is the one to give it (default: a new one). One with
    a `priority` (messages.PRIORITIES) comes from a session that went by it.
    """
    from modulus.core.messages import new_id

    sock_path = _resolve_socket_path(session_id, home=home)
    if not sock_path.exists():
        return {"ok": False, "error": f"session '{session_id}' is not running"}
    payload = {
        "type": "message",
        "to_task": to_task,
        "from": from_info or {},
        "text": text,
    }
    speaks = _registry_entry(session_id, home).get("capabilities") or []
    keeps = protocol.MESSAGE_KEPT in speaks
    if keeps:
        payload["id"] = id = id or new_id()
    if priority and protocol.MESSAGE_PRIORITY in speaks:
        payload["priority"] = priority
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    if len(raw) - 1 > MAX_MESSAGE_BYTES:
        return {"ok": False, "error": f"message exceeds {MAX_MESSAGE_BYTES} byte limit"}
    reply, unsure = _ask(sock_path, raw, timeout)
    if not keeps or not unsure:
        return reply
    if found := _arrived(session_id, id, home):
        return {"ok": True, **found}
    # With the same id it can't run twice, also when the session takes the first one after all
    reply, unsure = _ask(sock_path, raw, timeout)
    if not unsure and reply.get("ok"):
        return reply
    if found := _arrived(session_id, id, home):
        return {"ok": True, **found}
    return {"ok": False, "id": id, "error": f"{reply.get('error')}; {_not_there(id)}"}


def _not_there(message_id: str) -> str:
    return (f"the message isn't there now, though a busy session may still take it. Sending it again with the id "
            f"{message_id} is safe: it runs once")


def message_state(session_id: str, message_id: str, home: Path | None = None,
                  timeout: float = _STATUS_SECONDS) -> dict[str, Any]:
    """
    How a message to a session stands (messages.status): asked of the session, or read from its file when that's closed or
    doesn't answer.
    """
    from modulus.core import messages

    raw = (json.dumps({"type": "message_status", "id": message_id}) + "\n").encode("utf-8")
    reply, _ = _ask(_resolve_socket_path(session_id, home=home), raw, timeout)
    if reply.get("ok") and reply.get("state"):
        return {k: v for k, v in reply.items() if k != "ok"}
    return messages.status(session_id, message_id, home)


def withdraw_message(session_id: str, message_id: str, sender: str = "", home: Path | None = None,
                     timeout: float = _CLIENT_TIMEOUT_SECONDS) -> dict[str, Any]:
    """
    Take back a message that `sender` (a session, or "" for the person) sent, and say how it stands (messages.withdraw):
    asked of the session that has it now, or done in its file when that has closed. OSError or ValueError when it can't be.
    """
    from modulus.core import messages

    session_id = messages.holder(session_id, message_id, home)
    entry = _registry_entry(session_id, home)
    if not entry or not session_alive(entry):
        return messages.withdraw(session_id, message_id, sender, home)
    if "withdraw" not in (entry.get("capabilities") or []):
        raise ValueError("that session runs an older Modulus, which can't take a message back")
    raw = (json.dumps({"type": "withdraw", "id": message_id, "from": {"session": sender}}) + "\n").encode("utf-8")
    reply, _ = _ask(_resolve_socket_path(session_id, home=home), raw, timeout)
    if not reply.get("ok"):
        raise ValueError(str(reply.get("error") or "the session refused"))
    return {key: value for key, value in reply.items() if key != "ok"}


def _arrived(session_id: str, message_id: str, home: Path | None) -> dict[str, Any] | None:
    """How a message whose reply never came stands, or None when it isn't there."""
    from modulus.core.messages import UNKNOWN

    try:
        found = message_state(session_id, message_id, home)
    except (OSError, ValueError):
        return None
    return found if found["state"] != UNKNOWN else None


def _ask(sock_path: Path, raw: bytes, timeout: float) -> tuple[dict[str, Any], bool]:
    """Send a one-line request. The reply or the error, and whether the session may have taken it without saying so."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    sent = False
    try:
        s.connect(str(sock_path))
        sent = True
        try:
            s.sendall(raw)
        except (BrokenPipeError, ConnectionResetError):
            reply_raw, err = _read_json_line(s, max_bytes=MAX_MESSAGE_BYTES)
            if err is None and reply_raw is not None:
                try:
                    data = json.loads(reply_raw.decode("utf-8"))
                    if isinstance(data, dict):
                        return data, False
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
            return {"ok": False, "error": "connection closed by peer"}, True
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        reply_raw, err = _read_json_line(s, max_bytes=MAX_MESSAGE_BYTES)
        if err is not None:
            return {"ok": False, "error": err}, True
        assert reply_raw is not None
        resp = json.loads(reply_raw.decode("utf-8"))
        return (resp, False) if isinstance(resp, dict) else ({"ok": False, "error": "invalid response"}, True)
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}, sent
    finally:
        try:
            s.close()
        except OSError:
            pass


def shell_output(session_id: str, task: int, shell: str, lines: int, home: Path | None = None) -> str:
    """
    The last lines a background shell of a live session printed. A request of its own rather than part of an attach,
    whose read-only clients send nothing. OSError when the session doesn't give it.
    """
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(_CLIENT_TIMEOUT_SECONDS)
        s.connect(str(_resolve_socket_path(session_id, home=home)))
        _send_json_line(s, {"type": "output", "output": {"task": task, "shell": shell, "lines": lines}})
        raw, err = _read_json_line(s, max_bytes=MAX_STREAM_BYTES)
    if err is not None or raw is None:
        raise OSError(err or "the session closed the connection")
    reply = json.loads(raw.decode("utf-8"))
    if not reply.get("ok"):
        raise OSError(str(reply.get("error") or "the session refused"))
    return str(reply.get("output") or "")


def find_live_session(prefix: str, home: Path | None = None) -> tuple[dict[str, Any] | None, str]:
    """Resolve a session's address, name, conversation or a unique prefix to a live registry entry, or explain why not."""
    from modulus.core.addresses import match

    matches = match(list_live_sessions(home), prefix)
    if not matches:
        return None, f"No live session matches '{prefix}'."
    if len(matches) > 1:
        return None, f"'{prefix}' matches {len(matches)} sessions; give more of the id."
    return matches[0], ""


class _Unconfirmed(OSError):
    """A message was sent, and the session didn't say whether it took it."""


class AttachConnection:
    """A read-only client of a live session: ``snapshot`` first, then ``messages()`` until it closes."""

    def __init__(self, session_id: str, home: Path | None = None, timeout: float = _CLIENT_TIMEOUT_SECONDS,
                 interactive: bool = True) -> None:
        sock_path = _resolve_socket_path(session_id, home=home)
        self._session_id, self._home = session_id, home
        self._send_lock = threading.Lock()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(timeout)
        try:
            self._sock.connect(str(sock_path))
            # A session on 0.59 or earlier goes by `attach`, not by the type
            hello = {"type": "attach", "attach": True, "interactive": interactive}
            self._sock.sendall((json.dumps(hello) + "\n").encode("utf-8"))
            self._buf = b""
            first = self._read_line()
        except OSError:
            self.close()
            raise
        if first is None or not first.get("ok"):
            self.close()
            raise OSError((first or {}).get("error", "the session closed the connection"))
        self.snapshot: dict[str, Any] = first
        self._sock.settimeout(None)

    def _read_line(self, deadline: float | None = None) -> dict[str, Any] | None:
        """The next message, or None when the session closed; TimeoutError at `deadline` (time.monotonic())."""
        while b"\n" not in self._buf:
            if deadline is not None:
                # The time left, not a new timeout: a busy session's events would restart that each time
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                self._sock.settimeout(left)
            if len(self._buf) > MAX_STREAM_BYTES:
                return None
            chunk = self._sock.recv(65536)
            if not chunk:
                return None
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        try:
            data = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return {"type": "bad"}
        return data if isinstance(data, dict) else {"type": "bad"}

    def messages(self) -> Iterator[dict[str, Any]]:
        """Yield stream messages; ends when the session closes or this client is closed."""
        while True:
            try:
                msg = self._read_line()
            except OSError:
                return
            if msg is None:
                return
            yield msg
            if msg.get("type") == "closed":
                return

    def _send(self, payload: dict[str, Any]) -> None:
        with self._send_lock:
            self._sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))

    @staticmethod
    def _input(task_id: int, text: str) -> dict[str, Any]:
        # An agent's input counts as the person's own, except for what only the person may give (@scope)
        sender = agent_session()
        return {"type": "input", "task": task_id, "text": text, **({"from_session": sender} if sender else {})}

    def send_input(self, task_id: int, text: str) -> None:
        """Type `text` into a task as the person's own input (plain text or an allowed command)."""
        self._send(self._input(task_id, text))

    def send_and_wait(self, task_id: int, text: str, timeout: float = _CLIENT_TIMEOUT_SECONDS,
                      id: str = "", priority: str = "", brief: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        Send `text` to a task and wait for the session to take it: {"queued", "output"?}, and from a session that keeps
        its messages the message's "id" (`id`, or a new one) and "state". OSError if it doesn't take it. With a `priority`
        (messages.PRIORITIES), a session that goes by it says which one the message has. A `brief` (its fields, brief.py) is
        for one that has the capability: OSError for another, and nothing is sent.
        """
        from modulus.core.messages import QUEUED, new_id

        speaks = self.snapshot.get("capabilities") or []
        priority = priority if protocol.MESSAGE_PRIORITY in speaks else ""
        if brief and protocol.MESSAGE_BRIEF not in speaks:
            raise OSError("that session can't take a brief")
        if protocol.MESSAGE_KEPT not in speaks:
            return self._send_once(task_id, text, timeout, "")
        id = id or new_id()
        why: OSError
        try:
            return self._send_once(task_id, text, timeout, id, priority, brief)
        except _Unconfirmed as exc:
            why = exc
        if (found := _arrived(self._session_id, id, self._home)) is None:
            # With the same id it can't run twice, also when the session takes the first one after all
            try:
                again = AttachConnection(self._session_id, self._home, timeout)
            except OSError:
                again = None
            try:
                if again is not None:
                    return again._send_once(task_id, text, timeout, id, priority, brief)
            except _Unconfirmed as exc:
                why = exc
            finally:
                if again is not None:
                    again.close()
            found = _arrived(self._session_id, id, self._home)
        if found is None:
            raise OSError(f"{str(why).partition(';')[0]}; {_not_there(id)}") from why
        return {"queued": found["state"] == QUEUED, **found}

    def _send_once(self, task_id: int, text: str, timeout: float, id: str, priority: str = "",
                   brief: dict[str, Any] | None = None) -> dict[str, Any]:
        ack = secrets.token_hex(8)
        deadline = time.monotonic() + timeout
        self._sock.settimeout(timeout)
        try:
            self._send({**self._input(task_id, text), "ack": ack, **({"id": id} if id else {}),
                        **({"priority": priority} if priority else {}), **({"brief": brief} if brief else {})})
            while (msg := self._read_line(deadline)) is not None:
                if msg.get("ack") == ack:
                    if msg.get("type") == "error":
                        raise OSError(str(msg.get("error") or "the session refused the message"))
                    return {k: v for k, v in msg.items()
                            if k in ("queued", "output", "id", "state", "why", "duplicate", "priority", "ahead",
                                     "brief")}
                if msg.get("type") == "closed":
                    break
        except TimeoutError as exc:
            raise _Unconfirmed(f"the session did not confirm the message in time (one started before 0.25 never does); "
                               f"{_MAYBE_SENT}") from exc
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise _Unconfirmed(f"the session closed the connection; {_MAYBE_SENT}") from exc
        finally:
            self._sock.settimeout(None)
        raise _Unconfirmed(f"the session closed the connection; {_MAYBE_SENT}")

    def shell_output(self, task_id: int, shell: str, lines: int) -> str:
        """The last lines a task's shell printed, also for a read-only client (see shell_output)."""
        return shell_output(self._session_id, task_id, shell, lines, home=self._home)

    def stop_background(self, task_id: int, kind: str, id: str) -> None:
        """Stop a task's "shell" or "monitor"; a `stop_result` message says how it went."""
        self._send({"type": "stop", "task": task_id, "kind": kind, "id": id})

    def answer(self, question_id: str, text: str) -> None:
        """Answer a pending question; an `answer_result` message says whether this answer won."""
        # An agent's answer names its session, for those the question went through
        sender = agent_session()
        self._send({"type": "answer", "id": question_id, "text": text, **({"from_session": sender} if sender else {})})

    def answer_and_wait(self, question_id: str, text: str, timeout: float = _CLIENT_TIMEOUT_SECONDS) -> bool:
        """Answer a pending question and wait for the session to say whether this answer won."""
        deadline = time.monotonic() + timeout
        self._sock.settimeout(timeout)
        try:
            self.answer(question_id, text)
            # Other stream messages arrive in between; only the reply to this answer matters
            while (msg := self._read_line(deadline)) is not None:
                if msg.get("type") == "answer_result" and msg.get("id") == question_id:
                    return bool(msg.get("accepted"))
                if msg.get("type") == "error":
                    raise OSError(str(msg.get("error") or "the session refused the answer"))
                if msg.get("type") == "closed":
                    break
        except TimeoutError as exc:
            raise OSError("the session did not confirm the answer in time; it may have been taken") from exc
        finally:
            self._sock.settimeout(None)
        raise OSError("the session closed the connection")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._sock.shutdown(socket.SHUT_RDWR)
        with contextlib.suppress(OSError):
            self._sock.close()
