# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Check for the verify_json task: one JSON object on stdout, and the exit status."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

env = {**os.environ, "PYTHONPATH": os.getcwd()}
A = '[agent]\nllm = "m"\n\n[provider.p]\ntype = "ollama"\n\n[llm.m]\nprovider = "p"\nmodel = "x"\n'
with tempfile.TemporaryDirectory() as t:
    r = Path(t)
    (r / "modulus.toml").write_text("[vars]\n")
    (r / "agents").mkdir()
    (r / "agents/a.toml").write_text(A)

    def go(*args):
        return subprocess.run([sys.executable, "-m", "modulus.main", "--project", t, "verify", *args], capture_output=True, text=True, env=env)

    x = go("--json")
    assert x.returncode == 0 and json.loads(x.stdout) == {"ok": True, "problems": []}, x
    (r / "agents/b.toml").write_text('[agent]\nllm = "missing"\n')
    x = go("--json")
    d = json.loads(x.stdout)
    assert x.returncode == 1 and d["ok"] is False and any("missing" in str(p) for p in d["problems"]), x
    assert all(isinstance(p, str) and "\x1b" not in p for p in d["problems"]), d
    assert "missing" in go().stdout
print("ok")
