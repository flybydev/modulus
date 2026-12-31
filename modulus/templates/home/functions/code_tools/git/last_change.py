# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
The last change of a conversation, for the agent that answers questions (code_ask): what whoever built it said in each
round, and where the work is. The conversation those agents share has only the last answer of a request that finished,
and all of how it was built would cost too much to send with each question.

The steps of flows/coding.toml keep it (`keep`), a queued merge says how it ended (`settled`), and the route step puts it
in the question's message (`brief`), so the system prompt stays the same and memory doesn't save it.
"""

import fcntl
import json
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from modulus.core.crash import scrub_secrets

# In the home project, one file per conversation, until nothing has touched it for this long
FOLDER = Path(".modulus") / "last-change"
KEPT_SECONDS = 30 * 24 * 3600
# In characters: the last answer, the first one, and those between them all together (some 1,500 tokens in all)
LAST_CHARS, FIRST_CHARS, BETWEEN_CHARS = 3000, 1500, 1500
REQUEST_CHARS = 500
REASON_CHARS = 500
NOTE = ("What the agent that made the last change in this conversation said of it, round by round: later rounds may have "
        "corrected earlier ones. Use it when the question is about that change, and check it against the code")


def file_of(ctx) -> Path | None:
    session, root = getattr(ctx, "session_id", None), getattr(ctx, "root", None)
    if not session or root is None:
        return None
    name = re.sub(r"[^\w.-]", "_", str(session))
    return (Path(root) / FOLDER / f"{name}.json").absolute()


def _clip(text: str, limit: int) -> str:
    text = scrub_secrets(text.strip())
    return text if len(text) <= limit else f"{text[:limit]} [cut: {len(text)} characters in all]"


def _cleaned(work: dict[str, Any]) -> dict[str, Any]:
    """The merge facts, with a reason that can hold a test's or git's output made short and without secrets."""
    reason = work.get("why_not_merged")
    return {**work, "why_not_merged": _clip(str(reason), REASON_CHARS)} if reason else work


@contextmanager
def _locked(folder: Path) -> Iterator[None]:
    """One writer at a time, threads and processes alike: a queued merge ends while the next request goes on."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(folder / ".lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield


def _read(file: Path) -> dict[str, Any]:
    try:
        found = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _write(file: Path, change: dict[str, Any]) -> None:
    """Write it, with the folder locked."""
    # Replaced whole: a question can read it meanwhile
    new = file.with_suffix(".tmp")
    new.write_text(json.dumps(change), encoding="utf-8")
    os.replace(new, file)
    for old in file.parent.glob("*.json"):
        if time.time() - old.stat().st_mtime > KEPT_SECONDS:
            old.unlink(missing_ok=True)


def keep(ctx, rounds: list[dict[str, str]], work: dict[str, Any]) -> None:
    """Keep the change a request made so far: its `rounds` (change_report.rounds), and what became of the `work`."""
    file = file_of(ctx)
    if file is None or not rounds:
        return
    last = len(rounds) - 1
    limits = [LAST_CHARS if n == last else FIRST_CHARS if n == 0 else BETWEEN_CHARS // (last - 1) for n in range(last + 1)]
    change = {
        "note": NOTE, "request": _clip(str(getattr(ctx, "request", "") or ""), REQUEST_CHARS),
        "answers": [{"round": n, "answer": _clip(one["answer"], limit),
                     **({"then": _clip(one["why"], 200)} if one["why"] else {})}
                    for n, (one, limit) in enumerate(zip(rounds, limits, strict=True), 1)],
        "work": _cleaned(work)}
    try:
        with _locked(file.parent):
            _write(file, change)
    except OSError:
        pass    # the request matters more


def settled(file: Path | None, branch: str, work: dict[str, Any]) -> None:
    """The queued merge of `branch` ended: note how, unless a later change has taken its place."""
    if file is None:
        return
    try:
        with _locked(file.parent):
            change = _read(file)
            if (change.get("work") or {}).get("branch") == branch:
                _write(file, {**change, "work": _cleaned(work)})
    except OSError:
        pass    # the merge matters more


def brief(ctx) -> dict[str, Any] | None:
    """The last change of this conversation, None when there is none."""
    file = file_of(ctx)
    return (_read(file) or None) if file is not None else None
