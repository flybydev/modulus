# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Process liveness and ancestry helpers."""

import fcntl
import os
import subprocess
import time
from pathlib import Path
from typing import IO


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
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


def started_at(pid: int) -> float | None:
    """When a process started, in seconds since 1970 and give or take one, or None when `ps` doesn't say."""
    try:
        said = subprocess.run(["ps", "-o", "etime=", "-p", str(pid)], capture_output=True, text=True, timeout=5,
                              stdin=subprocess.DEVNULL, check=False).stdout.strip()
        # How long it runs: [[days-]hours:]minutes:seconds
        days, _, clock = said.rpartition("-")
        seconds = 0
        for part in clock.split(":"):
            seconds = seconds * 60 + int(part)
        return time.time() - seconds - int(days or 0) * 86400
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def hold_file(path: Path) -> IO[bytes]:
    """
    Make a file that `is_held` until what this returns is closed. The system lets go of it when the process ends,
    however it ends, and when it becomes another one (os.execv): unlike a pid, it's never taken for someone else's.
    """
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    held = open(path, "ab")
    try:
        fcntl.flock(held, fcntl.LOCK_EX)
    except OSError:
        held.close()
        raise
    return held


def is_held(path: Path | str) -> bool:
    """
    Whether the process that made this file with `hold_file` is there and still holds it. Yes too when that can't be
    seen now (too many open files, say): what's done for a process that is gone can't be taken back.
    """
    try:
        with open(path, "rb") as file:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _parents() -> dict[int, int]:
    """Each running process's parent, by pid; empty where neither /proc nor ps says."""
    parents: dict[int, int] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            # pid (name) state ppid ...: the name can hold spaces and parentheses
            parents[int(stat.parent.name)] = int(stat.read_text(errors="replace").rpartition(")")[2].split()[1])
        except (OSError, ValueError, IndexError):
            continue    # it ended meanwhile
    if parents:
        return parents
    try:
        listed = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    return {int(pid): int(parent) for pid, parent in (line.split() for line in listed.splitlines() if line.strip())}


def ancestors() -> list[int]:
    """The processes this one runs under, its parent first."""
    parents, found = _parents(), []
    pid = os.getppid()
    while pid > 0 and pid not in found:
        found.append(pid)
        pid = parents.get(pid, 0)
    return found
