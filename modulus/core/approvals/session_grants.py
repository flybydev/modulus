# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What the person allowed for the rest of a chat session, as keys a flow's tools choose (`git push`, `write: /srv/notes`).

One chat runs per process, so the store is process-wide, as modulus.core.settings is: every task and helper of the chat
shares it, and it lasts through /new, a retried request and another round of a flow. /restart and /update hand it to the
chat they start (`snapshot`). Nothing is written to disk, so a chat that's carried on later (--continue, --resume) starts
without it.
"""

import os
import re
from collections.abc import Iterable


def _in_any_worktree(key: str) -> str:
    """
    A key that names the worktree a request works in, with that path replaced by a name for every worktree of the
    repository: each request, and a retry of one, can get a new worktree, and the same action there is the same one.
    The repository's own folder is another place, so a key for a worktree doesn't cover it.
    """
    from modulus.core.resources.agent.workspace import ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
    origin, here = ORIGIN_WORKSPACE.get(), WORKSPACE_OVERRIDE.get()
    if not origin or not here or os.path.realpath(origin) == os.path.realpath(here):
        return key
    for root in sorted({here, os.path.realpath(here)}, key=len, reverse=True):
        key = re.sub(rf"(?<![\w./-]){re.escape(root)}(?![\w.-])", lambda _: f"<worktree of {origin}>", key)
    return key


class SessionGrants(set[str]):
    """A set of keys that knows a key again in a later request's worktree."""

    def add(self, key: str) -> None:
        super().add(_in_any_worktree(key))

    def update(self, *keys: Iterable[str]) -> None:
        super().update(_in_any_worktree(key) for some in keys for key in some)

    def __contains__(self, key: object) -> bool:
        return super().__contains__(_in_any_worktree(key) if isinstance(key, str) else key)


granted = SessionGrants()


def snapshot() -> list[str]:
    """Every key, for `restore` in the process a /restart starts."""
    return sorted(granted)


def restore(saved: object) -> None:
    """Allow what a `snapshot` holds again."""
    if isinstance(saved, list):
        granted.update(key for key in saved if isinstance(key, str))
