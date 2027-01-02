# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Running git in a folder and reading what it prints. A git command that fails isn't an error here: the caller looks at
`returncode`. What does raise is OSError (no git), and subprocess.TimeoutExpired when `timeout` seconds are given.
"""

import os
import subprocess
from pathlib import Path


def git(folder: str | Path, *args: str, env: dict[str, str] | None = None, timeout: float | None = None,
        errors: str = "surrogateescape") -> subprocess.CompletedProcess[str]:
    """
    `git <args>` in `folder`, with `env` added to the environment. A file name that isn't UTF-8 comes back so that it
    still opens the file; text that is shown or saved, where that can't be written, takes errors="replace".
    """
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, errors=errors,
                          env={**os.environ, **env} if env else None, timeout=timeout)


def git_out(folder: str | Path, *args: str, env: dict[str, str] | None = None) -> str:
    """What a git command that has to work prints, stripped: raises RuntimeError with git's error when it fails."""
    done = git(folder, *args, env=env)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout.strip()


def git_bytes(folder: str | Path, *args: str, input: bytes | None = None, env: dict[str, str] | None = None,
              timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
    """As git(), for the contents of files and patches: nothing decoded, no line ending changed. `input` is stdin."""
    return subprocess.run(["git", "-C", str(folder), *args], input=input, capture_output=True,
                          env={**os.environ, **env} if env else None, timeout=timeout)
