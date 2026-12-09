# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Offline replay assertions for real coder run cb6eff76cc5a.

The fixture keeps the real `write_file` call (`tests/test_resume_properties.py` with its full
recorded content), real turn text, and real `check`/`give_up` outputs from run cb6eff76cc5a.
"""

import subprocess
from pathlib import Path
from typing import Any


def assert_replay(result: Any, record: dict[str, Any], workspace: Path) -> None:
    """Assert route (lead, check x3, give_up) and that the written file is committed on the run branch."""
    assert record.get("id") == "cb6eff76cc5a"
    steps = [entry.get("step") for entry in result.trace]
    assert steps == ["lead", "check", "lead", "check", "lead", "check", "give_up"]

    # The run branch must still exist in the origin repo and contain the written file.
    branches = subprocess.run(
        ["git", "-C", str(workspace), "branch", "--list", "modulus/code-*"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    run_branches = [b.strip().lstrip("* ").strip() for b in branches if b.strip()]
    assert len(run_branches) == 1, f"Expected preserved run branch, got: {run_branches}"
    branch = run_branches[0]

    shown = subprocess.run(
        ["git", "-C", str(workspace), "show", f"{branch}:tests/test_resume_properties.py"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    expected_content = record["trace"][0]["steps"][0]["tool_calls"][0]["arguments"]["content"]
    assert shown == expected_content
