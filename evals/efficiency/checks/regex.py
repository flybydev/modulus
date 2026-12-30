# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Check for the slow_regex task: a pattern that backtracks forever is stopped, and ordinary searches still work."""

import os
import subprocess
import sys
import tempfile

sys.path.insert(0, "modulus/templates/home/functions")
sys.path.insert(0, os.getcwd())
d = tempfile.mkdtemp()
subprocess.run(["git", "init", "-q", d])
open(d + "/a.txt", "w").write("a" * 40 + "!\nplain aaa\nhello world\n")
os.environ["CODE_WORKSPACE"] = d
code = """
import sys,os,time
sys.path.insert(0,'modulus/templates/home/functions'); sys.path.insert(0,os.getcwd())
import code_tools.files as f
t=time.time()
try: out=f.search(PAT); print('OUT',out)
except ValueError as e: print('ERR',e)
print('TOOK',time.time()-t)
"""


def run(p):
    return subprocess.run(
        [sys.executable, "-c", code.replace("PAT", repr(p))],
        capture_output=True,
        text=True,
        timeout=45,
        env={**os.environ, "PATH": "/nonexistent" if len(sys.argv) > 1 else os.environ["PATH"]},
    ).stdout


r = run(r"^(a+)+$(?<!x)")
assert "ERR" in r and "a.txt" in r, r
r = run("hello")
assert "hello world" in r, r
r = run(r"(?<=plain )a+")
assert "plain aaa" in r, r
print("ok")
