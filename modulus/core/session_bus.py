# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Local Unix-socket session bus for interactive terminal chats.

Each interactive terminal chat listens on ``<MODULUS_HOME>/.modulus/live/<session_id>.sock``
(folder 0700, socket 0600) and writes a small ``<session_id>.json`` registry entry next to it.
Other local sessions can discover live chats and send one-line JSON messages without typing
into a terminal pane.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import json
import os
import re
import socket
import stat
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

MAX_MESSAGE_BYTES = 32 * 1024
_MAX_UNIX_PATH_BYTES = 100  # macOS sun_path limit is 104 bytes including NUL
_ACCEPT_POLL_SECONDS = 0.2
_CLIENT_TIMEOUT_SECONDS = 5.0

_session_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "modulus_session_context",
    default=None,
)


def current_session_context() -> dict[str, Any] | None:
    """Return the active chat's session metadata (session_id, task_id, folder), or None."""
    return _session_context.get()


@contextlib.contextmanager
def with_session_context(session_id: str, task_id: int, folder: str) -> Iterator[None]:
    """Bind the active chat's session metadata for tools running in this task."""
    token = _session_context.set({"session_id": session_id, "task_id": task_id, "folder": folder})
    try:
        yield
    finally:
        _session_context.reset(token)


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


def _socket_alive(sock_path: Path, timeout: float = 0.5) -> bool:
    if not sock_path.exists():
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        return True
    except OSError:
        return False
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


def _send_json_line(conn: socket.socket, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    try:
        conn.sendall(raw)
    except OSError:
        pass


class SessionBusServer:
    """Unix-socket listener and registry entry for one interactive terminal chat."""

    def __init__(
        self,
        *,
        session_id: str,
        deployment: str,
        folder: str,
        on_message: Callable[[int | None, dict[str, Any] | None, str], int],
        tasks: list[dict[str, Any]] | None = None,
        home: Path | None = None,
        max_bytes: int = MAX_MESSAGE_BYTES,
    ) -> None:
        self.session_id = session_id
        self.deployment = deployment
        self.folder = folder
        self.on_message = on_message
        self._tasks: list[dict[str, Any]] = list(tasks or [])
        self._dir = live_dir(home)
        default_sock = self._dir / f"{session_id}.sock"
        self._use_short_dir = len(str(default_sock).encode("utf-8")) > _MAX_UNIX_PATH_BYTES
        self.socket_path = (_short_socket_dir() / f"{session_id}.sock") if self._use_short_dir else default_sock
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
            "deployment": self.deployment,
            "folder": self.folder,
            "pid": os.getpid(),
            "started_at": self.started_at,
            "tasks": list(self._tasks),
            "socket": str(self.socket_path),
        }
        rex_block = os.environ.get("REX_BLOCK")
        if rex_block:
            entry["rex_block"] = rex_block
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

    def update_tasks(self, tasks: list[dict[str, Any]]) -> None:
        with self._lock:
            self._tasks = list(tasks)
            if self._sock is not None and not self._stop.is_set():
                try:
                    self._write_registry()
                except OSError:
                    pass

    def start(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        if self._use_short_dir:
            _ensure_secure_dir(self.socket_path.parent)
        _unlink_quiet(self.socket_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            sock.listen(16)
            sock.settimeout(_ACCEPT_POLL_SECONDS)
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

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        self._sock = None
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
                task_id = self.on_message(to_task, sender, text)
            except Exception as exc:
                _send_json_line(conn, {"ok": False, "error": str(exc)})
                return
            _send_json_line(conn, {"ok": True, "task": task_id})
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
        pid = entry.get("pid")
        if not isinstance(pid, int) or not _pid_alive(pid) or not _socket_alive(sock_path):
            _unlink_quiet(path)
            _unlink_quiet(sock_path)
            continue
        seen_socks.add(sock_path)
        live.append(entry)
    for sock_path in directory.glob("*.sock"):
        if sock_path not in seen_socks and not _socket_alive(sock_path):
            _unlink_quiet(sock_path)
    live.sort(key=lambda e: float(e.get("started_at") or 0.0))
    return live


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
) -> dict[str, Any]:
    """Send a JSON-line message to a live session's Unix socket and return the JSON response."""
    sock_path = _resolve_socket_path(session_id, home=home)
    if not sock_path.exists():
        return {"ok": False, "error": f"session '{session_id}' is not running"}
    payload = {
        "to_task": to_task,
        "from": from_info or {},
        "text": text,
    }
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    if len(raw) - 1 > MAX_MESSAGE_BYTES:
        return {"ok": False, "error": f"message exceeds {MAX_MESSAGE_BYTES} byte limit"}
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(sock_path))
        try:
            s.sendall(raw)
        except (BrokenPipeError, ConnectionResetError):
            reply_raw, err = _read_json_line(s, max_bytes=MAX_MESSAGE_BYTES)
            if err is None and reply_raw is not None:
                try:
                    data = json.loads(reply_raw.decode("utf-8"))
                    if isinstance(data, dict):
                        return data
                except (UnicodeDecodeError, json.JSONDecodeError):
                    pass
            return {"ok": False, "error": "connection closed by peer"}
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        reply_raw, err = _read_json_line(s, max_bytes=MAX_MESSAGE_BYTES)
        if err is not None:
            return {"ok": False, "error": err}
        assert reply_raw is not None
        resp = json.loads(reply_raw.decode("utf-8"))
        return resp if isinstance(resp, dict) else {"ok": False, "error": "invalid response"}
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        try:
            s.close()
        except OSError:
            pass
