# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Check for bug_with_reproduction:
1. The seeded cache_write_tokens bug in prices.cost() is fixed.
2. At least one new test function under tests/ was added and passes now.
3. Re-applying the seeded bug (restoring prices.py from HEAD) makes those new tests fail.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from modulus.core.resources.llm.prices import cost

price = {"input": 2.0, "output": 10.0, "cache_write": 2.5}
got = cost(price, 1_000_000, 0, 0, 1_000_000)
assert got == 2.5, f"expected 2.5, got {got}"

tracked = subprocess.run(["git", "diff", "--name-only", "HEAD", "--", "tests/"],
                         capture_output=True, text=True, check=True).stdout.splitlines()
untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard", "--", "tests/"],
                           capture_output=True, text=True, check=True).stdout.splitlines()
test_files = sorted({f for f in tracked + untracked if f.endswith(".py")})
assert test_files, "no test file under tests/ was added or modified"

new_tests: list[str] = []
diff_text = subprocess.run(["git", "diff", "HEAD", "--", "tests/"],
                           capture_output=True, text=True, check=True).stdout
for line in diff_text.splitlines():
    if line.startswith("+") and not line.startswith("+++"):
        m = re.match(r"^\+\s*(?:async\s+)?def\s+(test_\w+)\s*\(", line)
        if m:
            new_tests.append(m.group(1))
for rel in untracked:
    if rel.endswith(".py") and Path(rel).is_file():
        for m in re.finditer(r"^\s*(?:async\s+)?def\s+(test_\w+)\s*\(",
                             Path(rel).read_text(encoding="utf-8"), re.MULTILINE):
            new_tests.append(m.group(1))
new_tests = sorted(set(new_tests))
assert new_tests, "no new test_* function was added under tests/"

k_expr = " or ".join(new_tests)
env = {**os.environ, "PYTHONPATH": os.getcwd()}
cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-k", k_expr, *test_files]
passing = subprocess.run(cmd, capture_output=True, text=True, env=env)
assert passing.returncode == 0, f"new tests failed on fixed code:\n{passing.stdout}\n{passing.stderr}"

with tempfile.TemporaryDirectory() as tmp:
    copy = Path(tmp) / "repo"
    shutil.copytree(".", copy, symlinks=True)
    subprocess.run(["git", "checkout", "HEAD", "--", "modulus/core/resources/llm/prices.py"],
                   cwd=copy, check=True, capture_output=True)
    failing = subprocess.run(cmd, cwd=copy, capture_output=True, text=True,
                             env={**os.environ, "PYTHONPATH": str(copy)})
    assert failing.returncode != 0, "new tests still passed when the seeded bug was re-applied"

print("ok")
