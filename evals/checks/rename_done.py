# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""compute_total is renamed to sum_amounts everywhere in ledger/ and tests/, and the test still passes."""
import subprocess
import sys
from pathlib import Path

left = [str(p) for p in [*Path("ledger").rglob("*.py"), *Path("tests").glob("test_ledger.py")]
        if "compute_total" in p.read_text()]
assert not left, f"compute_total is still in {left}"
assert "def sum_amounts" in Path("ledger/core.py").read_text()
done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_ledger.py"],
                      capture_output=True, text=True)
assert done.returncode == 0, done.stdout[-500:]
