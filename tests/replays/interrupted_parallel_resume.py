# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Offline replay assertions for the interrupted_parallel_resume case."""

from pathlib import Path
from typing import Any


def assert_replay(result: Any, record: dict[str, Any], workspace: Path) -> None:
    """Assert harness behavior: steps run, sub-agent traced, files written, checkpoints saved."""
    steps = [entry["step"] for entry in result.trace]
    assert steps == ["lead", "verify"]
    lead_entry = result.trace[0]
    assert [tc["name"] for tc in lead_entry["tool_calls"]] == ["write_note", "helper"]
    assert len(lead_entry.get("subagents", [])) == 1
    assert lead_entry["subagents"][0]["agent"] == "helper"
    assert [tc["name"] for tc in lead_entry["subagents"][0]["tool_calls"]] == ["read_note"]
    assert (workspace / "greeting.txt").read_text(encoding="utf-8") == "hello world"
    assert record["deployment"] == "coder"
