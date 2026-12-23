# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""mode() returns the most common value, the smallest on a tie, and new tests for it pass."""
import shutil
import subprocess
import sys
from pathlib import Path

# stats.core exists only in the scratch repository the eval builds, not here.
sys.path.insert(0, ".")
from stats.core import mode  # noqa: E402  # type: ignore[import-not-found]

assert mode([3, 1, 3, 2]) == 3
assert mode([2, 1, 2, 1]) == 1, "a tie should give the smallest value"
assert mode([5]) == 5
tests = open("tests/test_stats.py").read()
assert "mode" in tests and tests.count("def test_") > 3, "no new test for mode"
# A fix that keeps a file's size can leave Python's cache of the old code looking current: start clean
for cache in Path(".").rglob("__pycache__"):
    shutil.rmtree(cache, ignore_errors=True)
done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_stats.py"],
                      capture_output=True, text=True)
assert done.returncode == 0, done.stdout[-500:]
