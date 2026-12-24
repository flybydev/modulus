# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Durable state behind one interface.

Everything Modulus keeps between requests (run records, leases, later memories) goes through a
StateStore: byte values under relative "/"-separated keys, each with a generation that changes on
every write. A write can say which generation it expects (compare-and-swap), so several processes or
instances sharing one store never overwrite each other unnoticed. LocalStateStore keeps one file per
key in a project's .modulus folder; SQLiteStateStore keeps them all in one SQLite file
(`[state] backend = "sqlite"`); MemoryStateStore is for tests. Other backends register in BACKENDS.
"""
from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


class Conflict(Exception):
    """A compare-and-swap precondition failed: the key is not at the generation the caller expected."""


@dataclass
class Entry:
    data: bytes
    # Opaque; changes on every write
    generation: str


class _Any:
    def __repr__(self) -> str:
        return "ANY"


# "No precondition" (None already means "must not exist")
ANY: Any = _Any()


class StateStore(Protocol):
    def get(self, key: str) -> Entry | None: ...

    def put(self, key: str, data: bytes, *, if_generation: Any = ANY) -> str: ...

    def delete(self, key: str, *, if_generation: Any = ANY) -> None: ...

    def list(self, prefix: str) -> list[str]: ...


def check_key(key: str) -> str:
    """Keys are relative paths; anything that could leave the store's folder is refused."""
    parts = key.split("/") if isinstance(key, str) else []
    if not key or key.startswith("/") or "\\" in key or "\0" in key or any(p in ("..", "") for p in parts):
        raise ValueError(f"Invalid state key {key!r}: use a relative path like 'runs/dep/id.json' without '..'")
    return key


def _check(current: str | None, expected: Any, key: str) -> None:
    if expected is ANY:
        return
    if expected != current:
        raise Conflict(f"{key!r} is at generation {current!r}, not {expected!r}")


class MemoryStateStore:
    """A dict behind a lock, for tests and single-process use."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[bytes, int]] = {}
        self._counter = 0
        self._lock = threading.Lock()

    def get(self, key: str) -> Entry | None:
        check_key(key)
        with self._lock:
            found = self._data.get(key)
        return None if found is None else Entry(found[0], str(found[1]))

    def put(self, key: str, data: bytes, *, if_generation: Any = ANY) -> str:
        check_key(key)
        with self._lock:
            found = self._data.get(key)
            _check(None if found is None else str(found[1]), if_generation, key)
            self._counter += 1
            self._data[key] = (bytes(data), self._counter)
            return str(self._counter)

    def delete(self, key: str, *, if_generation: Any = ANY) -> None:
        check_key(key)
        with self._lock:
            found = self._data.get(key)
            _check(None if found is None else str(found[1]), if_generation, key)
            self._data.pop(key, None)

    def list(self, prefix: str) -> list[str]:
        with self._lock:
            return sorted(k for k in self._data if k.startswith(prefix))


LOCK_NAME = ".state.lock"


def _generation(data: bytes, st: os.stat_result) -> str:
    # Each write replaces the file, so the inode and mtime change; the hash covers the rest
    return f"{hashlib.sha256(data).hexdigest()[:16]}-{st.st_mtime_ns}-{st.st_ino}"


class LocalStateStore:
    """One file per key under `root`. Writes are atomic, and an flock makes compare-and-swap safe across threads and processes."""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        return self.root / check_key(key)

    def _read(self, path: Path) -> Entry | None:
        try:
            with open(path, "rb") as f:
                st = os.fstat(f.fileno())
                data = f.read()
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
            return None
        return Entry(data, _generation(data, st))

    def get(self, key: str) -> Entry | None:
        return self._read(self._path(key))

    def _locked(self):
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.root / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def put(self, key: str, data: bytes, *, if_generation: Any = ANY) -> str:
        path = self._path(key)
        fd = self._locked()
        try:
            current = self._read(path)
            _check(current.generation if current else None, if_generation, key)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
                                                 delete=False) as tmp:
                    tmp_path = tmp.name
                    tmp.write(data)
                os.replace(tmp_path, path)
                tmp_path = None
            finally:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            written = self._read(path)
            return written.generation if written else ""
        finally:
            os.close(fd)

    def delete(self, key: str, *, if_generation: Any = ANY) -> None:
        path = self._path(key)
        if not self.root.is_dir():
            _check(None, if_generation, key)
            return
        fd = self._locked()
        try:
            current = self._read(path)
            _check(current.generation if current else None, if_generation, key)
            path.unlink(missing_ok=True)
        finally:
            os.close(fd)

    def list(self, prefix: str) -> list[str]:
        keys = []
        if not self.root.is_dir():
            return keys
        # Walk only the folder the prefix names, then filter by the full prefix
        start = self.root / prefix.rsplit("/", 1)[0] if "/" in prefix else self.root
        if not start.is_dir() or ".." in prefix.split("/"):
            return keys
        for dirpath, _, names in os.walk(start):
            for name in names:
                if name == LOCK_NAME or (name.startswith(".") and name.endswith(".tmp")):
                    continue
                key = (Path(dirpath) / name).relative_to(self.root).as_posix()
                if key.startswith(prefix):
                    keys.append(key)
        return sorted(keys)


class SQLiteStateStore:
    """
    One SQLite database file (the standard library's sqlite3, no server): every key a row. A write takes the
    database's write lock (BEGIN IMMEDIATE) before checking the generation, so compare-and-swap holds across
    threads and processes, and many keys cost one file instead of one each. WAL mode lets readers carry on while
    a write runs. Each call opens its own connection: sqlite3 connections can't be shared between threads.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        import sqlite3
        import time

        # Several processes can open a new database at once. Switching to WAL needs the database to itself and
        # can fail at once with "database is locked" instead of waiting, so retry; the mode is kept in the file,
        # so only the first opener has to switch it.
        deadline = time.monotonic() + 30
        while True:
            try:
                with self._connect() as db:
                    if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                        db.execute("PRAGMA journal_mode=WAL")
                    db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, data BLOB NOT NULL, "
                               "generation TEXT NOT NULL)")
                return
            except sqlite3.OperationalError as e:
                if ("locked" not in str(e) and "busy" not in str(e)) or time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    def _connect(self):
        import sqlite3

        # isolation_level=None: transactions are begun here, explicitly, so a write can take the lock first
        return _Closing(sqlite3.connect(self.path, timeout=30, isolation_level=None))

    def get(self, key: str) -> Entry | None:
        with self._connect() as db:
            row = db.execute("SELECT data, generation FROM state WHERE key = ?", (check_key(key),)).fetchone()
        return Entry(bytes(row[0]), row[1]) if row else None

    def put(self, key: str, data: bytes, *, if_generation: Any = ANY) -> str:
        import uuid

        key = check_key(key)
        generation = uuid.uuid4().hex
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT generation FROM state WHERE key = ?", (key,)).fetchone()
                _check(row[0] if row else None, if_generation, key)
                db.execute("INSERT INTO state (key, data, generation) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE "
                           "SET data = excluded.data, generation = excluded.generation", (key, data, generation))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return generation

    def delete(self, key: str, *, if_generation: Any = ANY) -> None:
        key = check_key(key)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT generation FROM state WHERE key = ?", (key,)).fetchone()
                _check(row[0] if row else None, if_generation, key)
                db.execute("DELETE FROM state WHERE key = ?", (key,))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def list(self, prefix: str) -> list[str]:
        with self._connect() as db:
            rows = db.execute("SELECT key FROM state WHERE substr(key, 1, ?) = ? ORDER BY key",
                              (len(prefix), prefix)).fetchall()
        return [row[0] for row in rows]


class _Closing:
    """A sqlite3 connection that closes at the end of a with block (sqlite3's own only ends a transaction)."""

    def __init__(self, connection: Any):
        self.connection = connection

    def __enter__(self) -> Any:
        return self.connection

    def __exit__(self, *exc: Any) -> None:
        self.connection.close()


def _sqlite(root: Path, config: dict[str, Any]) -> StateStore:
    path = Path(str(config.get("path") or ".modulus/state.db")).expanduser()
    return SQLiteStateStore(path if path.is_absolute() else Path(root) / path)


# Backends by name; packs can add their own. Each takes (project_root, [state] table).
BACKENDS: dict[str, Callable[[Path, dict[str, Any]], StateStore]] = {
    "local": lambda root, config: LocalStateStore(Path(root) / ".modulus"),
    "memory": lambda root, config: MemoryStateStore(),
    "sqlite": _sqlite,
}


def open_state(project_root: str | Path, config: dict[str, Any]) -> StateStore:
    """The store modulus.toml's [state] table names (the project's .modulus folder by default)."""
    table = config.get("state") or {}
    backend = table.get("backend", "local")
    if not isinstance(backend, str) or backend not in BACKENDS:
        raise ValueError(f"modulus.toml [state] backend {backend!r} is unknown: available backends are "
                         f"{', '.join(sorted(BACKENDS))}")
    return BACKENDS[backend](Path(project_root), table)
