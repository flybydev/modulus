# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""`modulus insights`: what the agents did in this project's saved sessions, and the workarounds among it."""
import json
from pathlib import Path

import typer

from modulus.core.insights import load_sessions, report_for


def insights(since: float | None = None, session: str | None = None, as_json: bool = False) -> int:
    sessions = load_sessions(Path.cwd(), since_days=since, session=session)
    report = report_for(sessions)
    if as_json:
        typer.echo(json.dumps(report.to_dict(), indent=2))
        return 0
    if not sessions:
        typer.echo("No saved sessions here: conversations are kept on disk by agents with `persist = true` "
                   "in their conversation memory (the code agent's are).")
        return 0
    typer.echo(report.summary())
    return 0
