# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Another Python that imports this checkout's `modulus`.

On its own a new Python takes `modulus` from its current folder, or else the one that's installed, which may be another
checkout: the test would pass or fail on code that isn't here. Start each one that imports `modulus`, `tests` or
`code_tools` with these.
"""

import os
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

from tests.support.paths import FUNCTIONS, ROOT


def python_command(*args: str) -> list[str]:
    """The command of a Python that doesn't look in its current folder for what it imports."""
    return [sys.executable, "-P", *args]


def python_env(env: Mapping[str, str] | None = None, code_tools: bool = False) -> dict[str, str]:
    """`env` (by default this process's) for a Python that imports this checkout, and the agent's `code_tools` if asked."""
    folders = [str(ROOT), *([str(FUNCTIONS)] if code_tools else [])]
    return {**(os.environ if env is None else env), "PYTHONPATH": os.pathsep.join(folders)}


def run_python(*args: str, env: Mapping[str, str] | None = None, code_tools: bool = False,
               **options: Any) -> subprocess.CompletedProcess[str]:
    """Run it to its end, keeping its output as text."""
    return subprocess.run(python_command(*args), env=python_env(env, code_tools), **{
        "capture_output": True, "text": True, **options})


def start_python(*args: str, env: Mapping[str, str] | None = None, code_tools: bool = False,
                 **options: Any) -> subprocess.Popen[str]:
    """Start it and go on, with its output as text where the options keep it."""
    return subprocess.Popen(python_command(*args), env=python_env(env, code_tools), **{"text": True, **options})
