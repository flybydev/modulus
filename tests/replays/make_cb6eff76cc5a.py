# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Regenerate tests/replays/coder_cb6eff76cc5a.json from the local run record
~/.modulus/.modulus/runs/coder/cb6eff76cc5a.json, keeping only real recorded
turns, tool calls, and step outputs (scrubbed via export_run_test).
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from modulus.cli.commands.runs import export_run_test
from modulus.core.runs import RunRecord

SRC = Path.home() / ".modulus" / ".modulus" / "runs" / "coder" / "cb6eff76cc5a.json"
OUT = Path(__file__).parent / "coder_cb6eff76cc5a.json"


def main() -> None:
    raw = json.loads(SRC.read_text(encoding="utf-8"))
    with TemporaryDirectory() as tmp:
        export_run_test("coder", RunRecord(SRC, raw), Path(tmp))
        scrubbed = json.loads((Path(tmp) / "coder_cb6eff76cc5a.json").read_text(encoding="utf-8"))

    orig_steps = scrubbed["trace"][0]["steps"]
    # Step 4 is round-1 lead; steps 5..10 are check, lead, check, lead, check, give_up.
    lead_r1 = orig_steps[4]
    wf_idx, wf_call = next(
        (i, tc) for i, tc in enumerate(lead_r1.get("tool_calls") or []) if tc.get("name") == "write_file"
    )
    # Find the turn that issued that write_file call and the final turn of round-1 lead.
    wf_turn = next(
        (t for t in (lead_r1.get("turns") or []) if wf_idx in (t.get("calls") or [])),
        {"turn": 1, "text": "", "calls": [wf_idx]},
    )
    last_turn = (lead_r1.get("turns") or [{}])[-1]

    trimmed_lead_r1 = {
        "step": lead_r1["step"],
        "agent": lead_r1["agent"],
        "round": 1,
        "turns": [
            {"turn": 1, "text": wf_turn.get("text") or "", "calls": [0]},
            {"turn": 2, "text": last_turn.get("text") or "", "calls": []},
        ],
        "tool_calls": [wf_call],
        "output": lead_r1.get("output") or "",
    }

    trimmed_steps = [trimmed_lead_r1]
    for step in orig_steps[5:]:
        entry: dict = {"step": step["step"]}
        if step.get("agent"):
            entry["agent"] = step["agent"]
            entry["turns"] = [{"turn": 1, "text": step.get("output") or "", "calls": []}]
            entry["tool_calls"] = []
        if step.get("type"):
            entry["type"] = step["type"]
        if step.get("round") is not None:
            entry["round"] = step["round"]
        out_str = step.get("output") or ""
        if step["step"] == "check" and out_str:
            try:
                parsed = json.loads(out_str)
                if isinstance(parsed, dict):
                    trimmed_check = {
                        k: parsed[k]
                        for k in ("passed", "summary", "verdict", "new_failures", "changed")
                        if k in parsed
                    }
                    out_str = json.dumps(trimmed_check, ensure_ascii=False)
            except json.JSONDecodeError:
                pass
        entry["output"] = out_str
        trimmed_steps.append(entry)

    out_data = {
        "deployment": "coder",
        "id": scrubbed["id"],
        "node": scrubbed.get("node", "chat"),
        "text": scrubbed.get("text", ""),
        "status": scrubbed.get("status", "done"),
        "kind": "coder_worktree",
        "trace": [{"node": "code", "steps": trimmed_steps}],
    }
    OUT.write_text(json.dumps(out_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
