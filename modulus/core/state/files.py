# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Files that several threads and processes use at once: one that's replaced whole, so that nobody reads half of it, and
one that's held, so that only one of them does something.
"""

import contextlib
import fcntl
import json
import os
import secrets
import stat
from pathlib import Path
from typing import IO, Any


def write_atomic(path: Path, data: bytes | str, *, private: bool = False, durable: bool = False) -> None:
    """
    Put `data` (text as UTF-8) in place of the file at `path`, whose folder has to be there. Who reads it meanwhile gets
    the old file or the new one, whole, and an error leaves the old one and nothing beside it.

    A file that was there keeps its permissions. `private` makes it one only its owner can read, whatever it was. The
    temporary file is never open to more people than the file itself. `durable` waits until the data is on the disk.
    """
    mode = 0o600 if private else _permissions(path)
    # Hidden, and without the file's name: that may be as long as a name can be
    temporary = path.with_name(f".{secrets.token_hex(8)}.tmp")
    try:
        opened = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
        with open(opened, "wb") as file:
            if mode is not None:
                os.fchmod(file.fileno(), mode)
            file.write(data.encode("utf-8") if isinstance(data, str) else data)
            if durable:
                file.flush()
                os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise


def read_json_table(path: Path) -> dict[str, Any] | None:
    """The JSON object in a file, or None when it's gone, can't be read, or holds something else."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _permissions(path: Path) -> int | None:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return None


def hold_file(path: Path, *, shared: bool = False, wait: bool = True, private: bool = False) -> IO[bytes]:
    """
    Hold the file at `path`, made when it isn't there (its folder has to be), until what this returns is closed. The
    system lets go of it when the process ends, however it ends, and when it becomes another one (os.execv): unlike a
    pid, it's never taken for someone else's. Two threads of one process keep each other out too.

    Several can hold it `shared`, and none alone then. Without `wait`, BlockingIOError when it can't be had now.
    `private` makes a new file one only its owner can open, and so hold.
    """
    held = open(path, "ab", opener=lambda name, flags: os.open(name, flags, 0o600 if private else 0o666))
    try:
        fcntl.flock(held, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if wait else fcntl.LOCK_NB))
    except BaseException:
        held.close()
        raise
    return held


def is_held(path: Path | str) -> bool:
    """
    Whether someone has the file with `hold_file`, and not shared. Yes too when that can't be seen now (too many open
    files, say): what's done for a process that is gone can't be taken back.
    """
    try:
        with open(path, "rb") as file:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False
