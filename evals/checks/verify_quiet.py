# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The verify_quiet case's check: `modulus verify --quiet` prints nothing, and exits 1 with problems and 0 without."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

modulus = [sys.executable, "-m", "modulus.main"]
env = {**os.environ, "PYTHONPATH": os.getcwd()}
with tempfile.TemporaryDirectory() as folder:
    root = Path(folder)
    (root / "modulus.toml").write_text("[vars]\n")
    (root / "agents").mkdir()
    (root / "agents" / "a.toml").write_text('[agent]\nllm = "m"\n\n[provider.p]\ntype = "ollama"\n\n'
                                            '[llm.m]\nprovider = "p"\nmodel = "x"\n')
    good = subprocess.run(modulus + ["--project", str(root), "verify", "--quiet"], capture_output=True, text=True, env=env)
    assert good.returncode == 0, good
    assert good.stdout.strip() == "", repr(good.stdout)
    (root / "agents" / "b.toml").write_text('[agent]\nllm = "missing"\n')
    bad = subprocess.run(modulus + ["--project", str(root), "verify", "--quiet"], capture_output=True, text=True, env=env)
    assert bad.returncode == 1, bad
    assert bad.stdout.strip() == "", repr(bad.stdout)
print("ok")
