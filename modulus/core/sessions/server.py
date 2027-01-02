# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The listening side of the session bus (bus.py): the socket and registry entry of one interactive terminal chat.

Each connection gets a thread. One request gives one reply, except an attach, which streams what the session publishes until
either side leaves.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import queue
import select
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from modulus.core.sessions import protocol
from modulus.core.sessions.bus import (
    ATTACH_QUEUE_SIZE,
    CLIENT_TIMEOUT_SECONDS,
    MAX_MESSAGE_BYTES,
    MAX_OUTPUT_LINES,
    MAX_STREAM_BYTES,
    ensure_secure_dir,
    live_dir,
    read_json_line,
    send_json_line,
    short_socket_dir,
    unlink_quiet,
)
from modulus.core.state.files import write_atomic

_MAX_UNIX_PATH_BYTES = 100  # macOS sun_path limit is 104 bytes including NUL
_ACCEPT_POLL_SECONDS = 0.2
# Connections that wait for a busy session to take them; macOS refuses the next one, and allows no more than 128
_BACKLOG = 128
# How long a viewer's connection stays open after a send to it failed, for the messages it had already sent
_DRAIN_SECONDS = 1.0
_CLOSE = object()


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
        # `on_message` and `on_input` take an `id` and a `priority`, and keep what they're given (modulus/core/sessions/messages.py)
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
        self.socket_path = (short_socket_dir() / f"{session_id}-{home_key}.sock") if self._use_short_dir else default_sock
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
        write_atomic(self.registry_path, json.dumps(self._entry_dict(), indent=2) + "\n", private=True)

    def update_tasks(self, tasks: list[dict[str, Any]], merging: int = 0) -> None:
        """Write what the session's tasks are doing, and how many merges it has queued or going, when that changed."""
        with self._lock:
            if self._sock is not None and not self._stop.is_set() and not self.socket_path.exists():
                # Something removed its files (a cleaned temporary folder, say)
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
        unlink_quiet(self.socket_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            sock.listen(_BACKLOG)
            sock.settimeout(_ACCEPT_POLL_SECONDS)
        except Exception:
            sock.close()
            unlink_quiet(self.socket_path)
            raise
        return sock

    def start(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._dir, 0o700)
        if self._use_short_dir:
            ensure_secure_dir(self.socket_path.parent)
        sock = self._listen()
        try:
            self._sock = sock
            self._write_registry()
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            unlink_quiet(self.socket_path)
            unlink_quiet(self.registry_path)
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
            person = {"from_person": True} if req.get("from_person") is True and not sender else {}
            return {"type": "answer_result", "id": qid, "accepted": bool(self._on_answer(qid, text, **sender, **person))}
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
        from modulus.core.sessions.messages import PRIORITIES, valid_id

        given = {key: req[key] for key in ("id", "priority") if req.get(key) is not None} if self._keeps else {}
        if "id" in given and not valid_id(given["id"]):
            raise ValueError(f"invalid message id: {str(given['id'])[:80]!r}")
        if "priority" in given and given["priority"] not in PRIORITIES:
            raise ValueError(f"invalid priority: {str(given['priority'])[:80]!r}. It's one of {', '.join(PRIORITIES)}")
        return given

    def _withdraw(self, message_id: Any, sender: Any) -> dict[str, Any]:
        from modulus.core.sessions import messages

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
        from modulus.core.sessions import messages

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
                    send_json_line(conn, {"ok": False, "error": f"snapshot failed: {exc}"})
                    return
            snap = {"ok": True, "type": "snapshot", "session_id": self.session_id, "conversation": self.conversation,
                    **({"name": self.name} if self.name else {}), **protocol.spoken(self._keeps),
                    "folder": self.folder,
                    "deployment": self.deployment, **({"reports_to": self.reports_to} if self.reports_to else {}),
                    **snap}
            if not self._send(conn, (json.dumps(snap, default=str) + "\n").encode("utf-8")):
                return
            conn.settimeout(CLIENT_TIMEOUT_SECONDS)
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
        unlink_quiet(self.socket_path)
        unlink_quiet(self.registry_path)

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
        conn.settimeout(CLIENT_TIMEOUT_SECONDS)
        try:
            raw, err = read_json_line(conn, max_bytes=self.max_bytes)
            if err is not None:
                send_json_line(conn, {"ok": False, "error": err})
                return
            assert raw is not None
            try:
                req = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                send_json_line(conn, {"ok": False, "error": f"invalid JSON: {exc}"})
                return
            if not isinstance(req, dict):
                send_json_line(conn, {"ok": False, "error": "request must be a JSON object"})
                return
            kind = req.get("type")
            if kind not in protocol.REQUESTS:
                # Also with a text: what a later version means by it isn't a message
                send_json_line(conn, {"ok": False, "error": protocol.unknown("request", kind)})
                return
            if kind == "attach":
                self._serve_attach(conn, interactive=req.get("interactive") is True)
                return
            if kind == "output":
                send_json_line(conn, self._handle_output(req.get("output")))
                return
            if kind == "message_status":
                send_json_line(conn, self._message_status(req.get("id")))
                return
            if kind == "withdraw":
                send_json_line(conn, self._withdraw(req.get("id"), req.get("from")))
                return
            to_task = req.get("to_task")
            if to_task is not None and (not isinstance(to_task, int) or isinstance(to_task, bool) or to_task < 1):
                send_json_line(conn, {"ok": False, "error": f"invalid to_task: {to_task!r}"})
                return
            text = req.get("text")
            if not isinstance(text, str) or not text.strip():
                send_json_line(conn, {"ok": False, "error": "text must be a non-empty string"})
                return
            sender = req.get("from")
            if sender is not None and not isinstance(sender, dict):
                send_json_line(conn, {"ok": False, "error": "'from' must be an object"})
                return
            try:
                taken = self.on_message(to_task, sender, text, **self._message_fields(req))
            except Exception as exc:
                send_json_line(conn, {"ok": False, "error": str(exc)})
                return
            send_json_line(conn, {"ok": True, **(taken if isinstance(taken, dict) else {"task": taken})})
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass
