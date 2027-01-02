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

docs/protocol.md is the spec of all of this; its version and message types are in modulus/core/sessions/protocol.py. This
module finds sessions and talks to them; the side that listens is server.py.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import re
import secrets
import socket
import stat
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

from modulus.core.process import is_pid_alive, started_at
from modulus.core.sessions import protocol

MAX_MESSAGE_BYTES = 32 * 1024
# How far apart in seconds the clocks may be that say when a process, a session and its socket started
_START_SLACK = 5.0
CLIENT_TIMEOUT_SECONDS = 5.0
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


def short_socket_dir() -> Path:
    """Return a short per-user directory for AF_UNIX sockets when live_dir() is too long."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path("/tmp") / f"modulus-{uid}"


def ensure_secure_dir(path: Path) -> None:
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


def owner_gone(entry: dict[str, Any]) -> bool:
    """
    Whether the process that wrote a registry entry has ended, also when another one has its pid by now: that one started
    after the entry's session did.
    """
    pid, began = entry.get("pid"), entry.get("started_at")
    if not isinstance(pid, int) or not is_pid_alive(pid):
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
    if not is_pid_alive(entry.get("pid")):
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


def unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def read_json_line(conn: socket.socket, max_bytes: int = MAX_MESSAGE_BYTES) -> tuple[bytes | None, str | None]:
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


def send_json_line(conn: socket.socket, payload: dict[str, Any]) -> None:
    raw = (json.dumps(payload) + "\n").encode("utf-8")
    try:
        conn.sendall(raw)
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
            unlink_quiet(path)
            continue
        if not isinstance(entry, dict):
            unlink_quiet(path)
            continue
        sid = str(entry.get("session_id") or path.stem)
        sock_path = Path(entry.get("socket") or (directory / f"{sid}.sock"))
        if not session_alive(entry, sock_path):
            # What it was doing is only in this entry. Imported here: reports builds on this module
            from modulus.core.sessions.reports import tell_if_died
            if tell_if_died(entry, home):
                unlink_quiet(path)
            unlink_quiet(sock_path)
            continue
        seen_socks.add(sock_path)
        live.append(entry)
    for sock_path in directory.glob("*.sock"):
        if sock_path not in seen_socks and not _socket_alive(sock_path) and not _just_made(sock_path):
            unlink_quiet(sock_path)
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


def registry_entry(session_id: str, home: Path | None = None) -> dict[str, Any]:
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
    link = str(registry_entry(session_id, home).get("reports_to") or "") if session_id else ""
    if not link:
        return None
    return Coordinator(link, session_alive(registry_entry(link, home)))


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
    timeout: float = CLIENT_TIMEOUT_SECONDS,
    id: str = "",
    priority: str = "",
) -> dict[str, Any]:
    """
    Send a JSON-line message to a live session's Unix socket and return the JSON response. One with an `id` in it comes
    from a session that keeps the message until it's handled; `id` is the one to give it (default: a new one). One with
    a `priority` (messages.PRIORITIES) comes from a session that went by it.
    """
    from modulus.core.sessions.messages import new_id

    sock_path = _resolve_socket_path(session_id, home=home)
    if not sock_path.exists():
        return {"ok": False, "error": f"session '{session_id}' is not running"}
    payload = {
        "type": "message",
        "to_task": to_task,
        "from": from_info or {},
        "text": text,
    }
    speaks = registry_entry(session_id, home).get("capabilities") or []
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
    from modulus.core.sessions import messages

    raw = (json.dumps({"type": "message_status", "id": message_id}) + "\n").encode("utf-8")
    reply, _ = _ask(_resolve_socket_path(session_id, home=home), raw, timeout)
    if reply.get("ok") and reply.get("state"):
        return {k: v for k, v in reply.items() if k != "ok"}
    return messages.status(session_id, message_id, home)


def withdraw_message(session_id: str, message_id: str, sender: str = "", home: Path | None = None,
                     timeout: float = CLIENT_TIMEOUT_SECONDS) -> dict[str, Any]:
    """
    Take back a message that `sender` (a session, or "" for the person) sent, and say how it stands (messages.withdraw):
    asked of the session that has it now, or done in its file when that has closed. OSError or ValueError when it can't be.
    """
    from modulus.core.sessions import messages

    session_id = messages.holder(session_id, message_id, home)
    entry = registry_entry(session_id, home)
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
    from modulus.core.sessions.messages import UNKNOWN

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
            reply_raw, err = read_json_line(s, max_bytes=MAX_MESSAGE_BYTES)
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
        reply_raw, err = read_json_line(s, max_bytes=MAX_MESSAGE_BYTES)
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
        s.settimeout(CLIENT_TIMEOUT_SECONDS)
        s.connect(str(_resolve_socket_path(session_id, home=home)))
        send_json_line(s, {"type": "output", "output": {"task": task, "shell": shell, "lines": lines}})
        raw, err = read_json_line(s, max_bytes=MAX_STREAM_BYTES)
    if err is not None or raw is None:
        raise OSError(err or "the session closed the connection")
    reply = json.loads(raw.decode("utf-8"))
    if not reply.get("ok"):
        raise OSError(str(reply.get("error") or "the session refused"))
    return str(reply.get("output") or "")


def find_live_session(prefix: str, home: Path | None = None) -> tuple[dict[str, Any] | None, str]:
    """Resolve a session's address, name, conversation or a unique prefix to a live registry entry, or explain why not."""
    from modulus.core.sessions.addresses import match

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

    def __init__(self, session_id: str, home: Path | None = None, timeout: float = CLIENT_TIMEOUT_SECONDS,
                 interactive: bool = True) -> None:
        sock_path = _resolve_socket_path(session_id, home=home)
        self._session_id, self._home = session_id, home
        self._send_lock = threading.Lock()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.settimeout(timeout)
        try:
            self._sock.connect(str(sock_path))
            hello = {"type": "attach", "interactive": interactive}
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

    def send_and_wait(self, task_id: int, text: str, timeout: float = CLIENT_TIMEOUT_SECONDS,
                      id: str = "", priority: str = "", brief: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        Send `text` to a task and wait for the session to take it: {"queued", "output"?}, and from a session that keeps
        its messages the message's "id" (`id`, or a new one) and "state". OSError if it doesn't take it. With a `priority`
        (messages.PRIORITIES), a session that goes by it says which one the message has. A `brief` (its fields, brief.py) is
        for one that has the capability: OSError for another, and nothing is sent.
        """
        from modulus.core.sessions.messages import QUEUED, new_id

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
            raise _Unconfirmed(f"the session did not confirm the message in time; "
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

    def answer(self, question_id: str, text: str, from_person: bool = True) -> None:
        """
        Answer a pending question; an `answer_result` message says whether this answer won. It's the keys of who looks at
        an attached viewer, unless `from_person` is false: then the session can't tell who it was.
        """
        # An agent's answer names its session, for those the question went through, and is never the person's
        sender = agent_session()
        who = {"from_session": sender} if sender else {"from_person": True} if from_person else {}
        self._send({"type": "answer", "id": question_id, "text": text, **who})

    def answer_and_wait(self, question_id: str, text: str, timeout: float = CLIENT_TIMEOUT_SECONDS,
                        from_person: bool = False) -> bool:
        """Answer a pending question and wait for the session to say whether this answer won."""
        deadline = time.monotonic() + timeout
        self._sock.settimeout(timeout)
        try:
            self.answer(question_id, text, from_person)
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
