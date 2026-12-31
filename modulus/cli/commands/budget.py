# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Show the current month's spend, budget cap, and runs waiting on the budget."""
from __future__ import annotations

from pathlib import Path

from modulus.core.budget import current_month, get_spend, load_budget_config
from modulus.core.project import load_project
from modulus.core.runs import RunStore
from modulus.core.state.store import open_state


def budget() -> bool:
    """Print the current UTC month's spend, cap, and any runs waiting on the budget."""
    root = Path.cwd()
    project = load_project(root)
    store = open_state(project.root, project.vars.state)
    month = current_month()
    spent = get_spend(store, month)
    cfg = load_budget_config(project.root)

    if cfg is not None:
        print(f"Budget ({month}): ${spent:.2f} of ${cfg.monthly:.2f}")
    else:
        print(f"Budget ({month}): ${spent:.2f} spent (no monthly cap configured)")

    waiting: list[tuple[str, str, str]] = []
    from modulus.cli.pick import runnable_flows
    for dep_name in runnable_flows(project):
        run_store = RunStore(project.root, dep_name, store=store)
        for record in run_store.list():
            wait = record.data.get("wait")
            if (
                record.status == "waiting"
                and isinstance(wait, dict)
                and wait.get("kind") == "budget"
            ):
                step = str(wait.get("step") or record.data.get("step") or "")
                waiting.append((dep_name, record.id, step))

    if waiting:
        print(f"Waiting on budget ({len(waiting)}):")
        for dep_name, run_id, step in waiting:
            step_part = f" (step: {step})" if step else ""
            print(f"  {dep_name}  {run_id}{step_part}")
    else:
        print("No runs waiting on the budget.")
    return True
