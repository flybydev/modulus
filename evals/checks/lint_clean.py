# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Check for lint_clean: total_cost works and changed Python files have no ruff findings."""
import math
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from modulus.core.resources.llm import prices

total_cost: Any = getattr(prices, "total_cost", None)
assert total_cost is not None, "prices.total_cost was not defined"
assert math.isclose(total_cost([0.1, None, 0.2]), 0.3), total_cost([0.1, None, 0.2])
assert total_cost([]) == 0.0

tracked = subprocess.run(["git", "diff", "--name-only", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.splitlines()
untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"],
                           capture_output=True, text=True, check=True).stdout.splitlines()
py_files = sorted({f for f in tracked + untracked if f.endswith(".py") and Path(f).is_file()})
assert py_files, "no Python files were changed"

ruff = str(Path(sys.executable).parent / "ruff")
if not Path(ruff).exists():
    ruff = shutil.which("ruff") or "ruff"
done = subprocess.run([ruff, "check", *py_files], capture_output=True, text=True)
assert done.returncode == 0, f"ruff findings:\n{done.stdout}\n{done.stderr}"
print("ok")
