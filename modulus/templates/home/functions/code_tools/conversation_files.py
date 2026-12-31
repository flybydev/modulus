# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What the code agent keeps about a conversation across restarts: one JSON file per conversation, in a folder per subject."""

import json
import re
import time
from pathlib import Path
from typing import Any

# A file nothing has touched for this long is deleted
KEPT_SECONDS = 30 * 24 * 3600


def conversation_file(folder: Path, session: str | None) -> Path | None:
    name = re.sub(r"[^\w.-]", "_", str(session or ""))
    return folder / f"{name}.json" if name else None


def read_kept(file: Path | None) -> dict[str, Any]:
    """What a file holds, empty without one or when it can't be read."""
    try:
        found = json.loads(file.read_text(encoding="utf-8")) if file is not None else {}
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def drop_old(folder: Path) -> None:
    for old in folder.glob("*.json"):
        if time.time() - old.stat().st_mtime > KEPT_SECONDS:
            old.unlink(missing_ok=True)
