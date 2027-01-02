# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Claude Code's transcripts: every conversation the person had with it, in any project. The first read in a session is asked
about, whatever else is allowed, and only the person's own yes counts, for that session at most.
"""

import fnmatch
import os
from pathlib import Path

from code_tools.approvals.actions import Action

# The session's yes. It isn't a `read:` rule, so none of those, saved or not, stands in for it
TRANSCRIPTS = "transcripts:claude"


def transcript_folders() -> list[Path]:
    """Where Claude Code keeps them, as named and with links followed."""
    bases = [Path.home() / ".claude", *([Path(own)] if (own := os.environ.get("CLAUDE_CONFIG_DIR")) else [])]
    named = [Path(os.path.abspath(base / "projects")) for base in bases]
    return list(dict.fromkeys([*named, *(folder.resolve() for folder in named)]))


def where(place: str | Path) -> str:
    """
    Whether a place, which may be a glob pattern, is "in" the transcripts, or "around" them, so that going through all of it
    reads them too. Else "". In any letter case, as macOS finds them.
    """
    found = ""
    for spelled in {os.path.normpath(place), os.path.realpath(place)}:
        parts = Path(spelled.casefold()).parts
        for folder in transcript_folders():
            wanted = Path(str(folder).casefold()).parts
            until = parts.index("**") if "**" in parts else len(parts)
            if all(part == name or fnmatch.fnmatchcase(name, part) for name, part in zip(wanted, parts[:until], strict=False)):
                if until >= len(wanted) or until < len(parts):
                    return "in"
                found = "around"
    return found


def transcripts_action(what: str, path: Path | None = None) -> Action:
    """Reading them: `what` says with which file or command."""
    return Action("read", f"Read Claude Code's transcripts, with {what}?\n\nThey hold your conversations with Claude Code, and what "
                          f"is read goes to the model's provider.", summary=f"read Claude Code's transcripts with {what}",
                  path=path or transcript_folders()[0], keys=(TRANSCRIPTS,), covers="Claude Code's transcripts", lasting=False,
                  person_decides=True, person_only=True, doing="read Claude Code's transcripts",
                  needs="reading Claude Code's transcripts needs the person's own approval, and no one can give it here")
