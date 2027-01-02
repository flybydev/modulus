# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Check for the pr_escape task: nothing from GitHub reaches the terminal as a control character."""

import contextlib
import io
import os
import re
import sys

sys.path.insert(0, os.getcwd())
# Where the task's commit has it. Today's checkout doesn't, so ruff sorts it as another package's
from modulus.core.github_pr import CheckFailure, PRError, PRInfo  # pyright: ignore[reportMissingImports]

import modulus.cli.commands.pr as pr

CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def run(found):
    def inspect(*a, **k):
        if isinstance(found, Exception):
            raise found
        return found

    pr.inspect_pr = inspect
    o, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
        ok = pr.pr_command("12")
    return ok, o.getvalue() + e.getvalue()


for bad in ("\x1b]0;owned\x07", "\x1b[2A", "\x1b[1;31m", "\x1b]8;;https://x.example\x1b\\", "\x07"):
    c = CheckFailure(
        name=f"unit{bad}-job",
        state=f"FAIL{bad}URE",
        link=f"https://ci.example/{bad}42",
        run_id=None,
        log=f"one{bad}-a\n{bad}two",
    )
    ok, out = run(
        PRInfo(
            number=12,
            title=f"Fix{bad}-add",
            url=f"https://g.example/{bad}12",
            head_branch=f"fea{bad}ture",
            base_branch=f"ma{bad}in",
            state="OPEN",
            repo=None,
            checks=[],
            failing_checks=[c],
        )
    )
    assert ok and not CONTROLS.search(out), repr(out)
    for want in (
        "Fix-add",
        "feature",
        "main",
        "https://g.example/12",
        "unit-job",
        "FAILURE",
        "https://ci.example/42",
        "one-a",
        "two",
    ):
        assert want in out, (want, out)
    ok, out = run(PRError(f"gh failed: no{bad}pe"))
    body = re.sub(r"\x1b\[(31|0)m", "", out)
    assert not ok and "nope" in body and not CONTROLS.search(body), repr(out)
print("ok")
