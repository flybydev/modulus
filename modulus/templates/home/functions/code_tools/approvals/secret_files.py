# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The question before a tool reads what may hold secrets: the file tools, commands and panes all ask it here."""

from dataclasses import replace
from pathlib import Path

from code_tools.approvals.paths import secrets_action
from code_tools.approvals.permissions import permit


def _secrets_allowed(what: str, path: Path | None = None) -> None:
    """
    Ask before something that would read secrets; raise when the person says no or no one can answer. With the `path` of
    the file or folder that's read, a deny rule for a folder it's in refuses it. A command only has names, in `what`.
    """
    refused = permit(replace(secrets_action(what), path=path))
    if refused:
        raise ValueError(refused)
