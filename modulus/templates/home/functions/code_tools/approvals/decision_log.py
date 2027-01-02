# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The log of decisions on actions that needed approval (approvals.jsonl), and of what went ahead by a saved rule or the
mode `allow` without one (allowed.jsonl), which permissions.py writes.
"""

import fcntl
import json
import os
import re
import time
from collections.abc import Collection
from pathlib import Path
from typing import Literal

from code_tools.approvals.actions import ONLY_THIS, Action, Verdict, can_be_saved
from code_tools.approvals.saved_rules import approval_mode, permission_workspace
from modulus.core.text import one_line

# What went ahead by a rule or a mode is only counted, so there's a limit to it: past this many bytes the file becomes
# the older one, in place of the one before
ALLOWED_LIMIT = 5_000_000

# Passwords as command lines hold them, on top of the key shapes scrub_secrets knows. Each pattern takes time in
# proportion to the text, whatever is in it: it tries a word (or a stretch of text) once, from its start, and doesn't
# go back into it (`(?>...)`, `*+`).
CREDENTIALS = [
    # scheme://user:password@host
    (re.compile(r"((?<![^@\s])(?>[^@\s]*?://[^/\s:@]*:))[^@\s]++(?=@)"), r"\1<redacted>"),
    # --db-password word: a word with a dash before the name it ends with (`api-key` has one of its own)
    (re.compile(r"(?i)((?<![\w-])\w*+-(?:[\w-]*+(?:(?<=password)|(?<=passwd)|(?<=token)|(?<=secret)|(?<=apikey))"
                r"|\w*+-[\w-]*+(?<=api-key))[ =]+)(\"[^\"]*\"|'[^']*'|\S+)"), r"\1<redacted>"),
    # DB_PASSWORD_2=word, "x-api-key: word"
    (re.compile(r"(?i)((?:\b(?>\w*?(?:password|passwd|token|secret|api_?key))|api-key)\w*+\s*+[=:]\s*+)"
                r"(\"[^\"]*\"|'[^']*'|\S+)"), r"\1<redacted>"),
    (re.compile(r"((?:^|\s)(?:-u|--user)[ =]?[^\s:]+:)\S+"), r"\1<redacted>"),
    (re.compile(r"(?i)(authorization:\s*(?:\w+\s+)?)[^\s'\"]+"), r"\1<redacted>"),
    (re.compile(r"(?i)(cookie:\s*)[^'\"\n]+"), r"\1<redacted>"),
    # mysqldump -pword: from the last such program before the -p, so no stretch is read twice
    (re.compile(r"(\b(?:mysql|mariadb|sshpass\b)(?:(?!\b(?:mysql|mariadb|sshpass\b))[^|;&\n])*?\s-p\s?)"
                r"(\"[^\"]*\"|'[^']*'|\S+)"), r"\1<redacted>"),
]


def decisions_file() -> Path:
    """Where decisions are logged, one JSON object per line: beside the home project's sessions and runs."""
    from modulus.core.project import home
    return home() / ".modulus" / "approvals.jsonl"


def allowed_file() -> Path:
    """Where what a rule or the mode let through is logged, apart from the decisions (see insights.decision_logs)."""
    return decisions_file().with_name("allowed.jsonl")


def _append(file: Path, line: str, limit: int | None = None) -> None:
    """Add a line to a log, and set the file aside as the older one when it's past its `limit`. May raise OSError."""
    file.parent.mkdir(parents=True, exist_ok=True)
    # One append per line, so sessions side by side don't mix theirs
    handle = os.open(file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(handle, line.encode("utf-8", errors="replace"))
        if limit is None or os.fstat(handle).st_size <= limit:
            return
        # One session renames it, and only while it's still the current file: a second rename would put the new, nearly
        # empty file in place of the older one. Who has it open writes on in the renamed file. Nobody waits: when
        # another session has the lock, it's being done. Not hold_file: it's the open log itself that is locked.
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.samestat(os.fstat(handle), os.stat(file)):
            os.replace(file, file.with_name(f"{file.stem}.1{file.suffix}"))
    finally:
        os.close(handle)


def scrubbed(text: str, limit: int = 300) -> str:
    from modulus.core.crash import scrub_secrets
    # Before cutting it: half a key doesn't look like one
    text = scrub_secrets(text)
    for pattern, clean in CREDENTIALS:
        text = pattern.sub(clean, text)
    return one_line(text, limit)


def _logged_key(key: str, action: str) -> str:
    """A key for the log. Its subcommand is a guess (`deploy --password word`): a word that was scrubbed goes here too."""
    first, *rest = key.split()
    return scrubbed(key if all(word.strip(":") in action for word in rest) else f"{first} <redacted>")


def log_decision(action: "Action", verdict: "Verdict | None", person: str | None, outcome: str, hard: bool = False,
         question: str = "", batched: bool = False, scope: str = "", by: Literal["", "rule", "mode", "session"] = "",
         rules: Collection[str] = (), answered_by: str = "") -> None:
    """
    Add a decision to the log: one the classifier or the person had a part in, one their @scope made beforehand (what
    in it allowed the action is `scope`), or what went ahead `by` a saved rule (all the `rules` it took), the mode
    `allow` or (Claude Code's transcripts) a yes for the session: that goes to a file of its own, so it can't push the person's decisions out
    of what's read of theirs. A log that can't be written is skipped.
    What the classifier said to avoid is logged when the agent is told so ("avoided", with no `person`: nobody decided).
    A question that waits for the person is logged when it's asked ("pending") and when it's answered, with its id.
    `person` is the answer to the question, and `answered_by` who gave it: human.PERSON, a session's id after
    human.FROM_SESSION, or human.UNKNOWN. Older lines don't say.
    """
    from modulus.core.resources.human import is_unattended
    from modulus.core.sessions.bus import current_conversation

    whole = scrubbed(action.brief, limit=len(action.brief) + 1000)
    line = json.dumps({
        "at": round(time.time(), 3),
        "session": current_conversation() or None,
        # The whole path: another repository's folder can have the same name
        "workspace": str(permission_workspace()),
        "kind": action.kind,
        "action": one_line(whole, 300),
        "keys": [_logged_key(key, whole) for key in action.keys if not key.startswith(ONLY_THIS)],
        "lasting": bool(action.keys and not hard and can_be_saved(action)),
        "mode": approval_mode(),
        "unattended": is_unattended(),
        "hard_limit": hard,
        "destructive": bool(action.danger or action.destructive),
        "classifier": {"answer": verdict.answer, "reason": scrubbed(verdict.reason)} if verdict is not None else None,
        "person": person,
        **({"answered_by": answered_by} if answered_by else {}),
        "outcome": outcome,
        # The second try of what the classifier said to avoid: `person` and `outcome` say what came of it
        **({"again": True} if verdict is not None and verdict.again else {}),
        **({"question": question} if question else {}),
        # One answer settled several actions
        **({"batched": True} if batched else {}),
        **({"scope": scope} if scope else {}),
        **({"by": by} if by else {}),
        **({"rules": [scrubbed(rule) for rule in rules]} if rules else {}),
    }, ensure_ascii=False) + "\n"
    try:
        if by:
            _append(allowed_file(), line, ALLOWED_LIMIT)
        else:
            _append(decisions_file(), line)
    except OSError:
        pass
