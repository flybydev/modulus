# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What needs a yes, as `permit` in permissions.py takes it, what the person can answer, and what the classifier said of it."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from modulus.core.approvals.allow_rules import broad

Kind = Literal["command", "write", "read", "terminal", "network", "message"]

YES = "yes"
YES_SESSION = "yes, for this session"
YES_ALWAYS = "yes, always"
# The two ways "always" is offered. Typed on its own, it's the narrower one
YES_WORKSPACE = f"{YES_ALWAYS} in this workspace"
YES_EVERYWHERE = f"{YES_ALWAYS} in every project"
NO = "no"

# The key of a command that's only remembered as it is, for the session: one that can't be split into parts, destroys
# something, or names files that may hold secrets
ONLY_THIS = "only this command: "
# How keys that aren't about a command or a folder start: a site, a pane, a session, a worker's file, a /connect tool
OTHER_KEYS = ("web:", "rex:", "message:", "listen:", "file:", "mcp:")


@dataclass(frozen=True)
class Action:
    """Something the agent wants to do, with what `permit` needs to decide on it and to ask about it."""
    kind: Kind
    # The question the person is asked. It shows all of what they'd approve
    question: str
    # The action in one line, for the classifier and the log ("": the command, or the question's first line)
    summary: str = ""
    command: str = ""
    path: Path | None = None
    # What a write puts in the file, for the person and the classifier: the path alone doesn't say what they'd allow
    change: str = ""
    # What "don't ask again" remembers: still-unapproved command keys (`git push`), folders, ... Empty: only this once
    keys: tuple[str, ...] = ()
    written: str = ""    # a pane's key with the label the agent wrote, for rules: `keys` has the pane's ID
    # What that covers, in the choices for it (`git push` with any arguments)
    covers: str = ""
    # What a saved rule for them covers, when that's said another way
    rule_covers: str = ""
    # Why it's dangerous (a hard limit) or destructive (its question stands out, and mode "allow" doesn't cover it)
    danger: str | None = None
    destructive: str | None = None
    # What it reads that may hold secrets. On its own (kind "read") that's a hard limit. On a command, the person
    # was asked about the secrets already, and the rest isn't left to a model
    secrets: str = ""
    # What the tool can judge better than `keys` can: the deny rule a command matches, whether the person's rules
    # (or the tool's own setting) allow all of it, and whether it runs in a sandbox that contains it
    denied: str | None = None
    asks: str | None = None    # and the ask rule
    allowed: bool = False
    contained: bool = False
    # What the request's @scope names that allows it, when only the tool can tell (a message to a Claude Code session)
    scoped: str = ""
    # Whether it stays in the workspace, so CODE_APPROVALS = "allow" covers it: for a command, whether it's sure to name
    # nothing it writes outside (classifier_facts.stays_inside). A path is checked, whatever this says
    in_workspace: bool = True
    # Whether the answer can be saved for good (not for a pane, whose id means nothing tomorrow)
    lasting: bool = True
    # The question asks about the whole session, so "yes" is remembered for it
    yes_lasts: bool = False
    # Only the person's own answer or rule allows it, not a mode or the classifier (a message to another session)
    person_decides: bool = False
    person_only: bool = False    # nor may another session's agent say yes for them (typing a /connect line)
    # For messages: "the person declined to <doing>", what needs approval, and what else to know when no one can give it
    doing: str = "run this command"
    needs: str = "this command needs a person's approval, and no one can approve it here"
    otherwise: str = ""
    # Fields for a chat to lay the question out (see ask_user)
    details: dict[str, Any] | None = None
    # It types into a pane, which the question's first line names
    typed: bool = False
    # Finds that pane's ID, which is part of what makes a later try the same action
    pane: Callable[[], str] | None = None
    # The same action in better words, when finding them takes a call to another program: only for a question that is asked
    asked: "Callable[[], Action] | None" = None

    @property
    def brief(self) -> str:
        return self.summary or self.command or next(iter(self.question.strip().splitlines()), "")


@dataclass(frozen=True)
class Verdict:
    """What the classifier said: "allow", "ask", "avoid", or "none" when it gave no answer that can be used."""
    answer: Literal["allow", "ask", "avoid", "none"]
    reason: str
    # It said so about the first try of the same action, and wasn't asked about this one (avoiding.py)
    again: bool = False


def can_be_saved(action: Action) -> bool:
    """Whether the answer can be saved as a rule: never for a key as broad as `python3`, which auto mode wouldn't count."""
    return action.lasting and not any(map(broad, action.keys))
