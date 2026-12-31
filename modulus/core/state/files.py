# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Files that other threads and processes read while they're written: each is replaced whole."""

import contextlib
import os
import secrets
import stat
from pathlib import Path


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


def _permissions(path: Path) -> int | None:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        return None
