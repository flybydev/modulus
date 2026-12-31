# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus insights`: what the agents did in this project's saved sessions, and the workarounds among it."""
import json
from pathlib import Path

import typer

from modulus.core.approvals.allow_rules import covered_by, suggestions
from modulus.core.insights import decision_logs, load_decisions, load_runs, load_sessions, report_for
from modulus.core.project import home


def insights(since: float | None = None, session: str | None = None, as_json: bool = False,
             until: float | None = None) -> int:
    sessions = load_sessions(Path.cwd(), since_days=since, session=session, until_days=until)
    report = report_for(sessions)
    # One session's view leaves out the cost by kind: runs aren't kept by session
    if session is None:
        report.add_runs(load_runs(Path.cwd(), since_days=since, until_days=until))
    # The person's logs, whichever project they work in
    logs = decision_logs(home())
    report.add_decisions([line for log in logs for line in load_decisions(
        log, since_days=since, session=session, until_days=until)])
    # From all of the decisions: a no from before `since`, or from another session, still counts
    report.suggested_rules = suggestions(load_decisions(logs[0]), covered_by(home() / "permissions.toml"))
    if as_json:
        typer.echo(json.dumps(report.to_dict(), indent=2))
        return 0
    if not sessions:
        typer.echo("No saved sessions here: conversations are kept on disk by agents with `persist = true` "
                   "in their conversation memory (the code agent's are).")
        if approvals := report.approvals_summary():
            typer.echo(f"\n{approvals}")
        return 0
    typer.echo(report.summary())
    return 0
