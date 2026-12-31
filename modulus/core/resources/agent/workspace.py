# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The folder a request works in, when that isn't the person's own checkout, and the checkout and branch it came from."""

import contextvars

# Per-call workspace override (used by AgentTool/Flow isolation = "worktree") so concurrent workers don't share os.environ
WORKSPACE_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_workspace", default=None)
ORIGIN_WORKSPACE: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_origin_workspace", default=None)
ORIGIN_BRANCH: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_origin_branch", default=None)
# The commit a flow's worktree started from when the person's checkout had uncommitted files: a snapshot of their
# working tree on top of the origin branch, so the work since it is the change (None: it started from the branch)
ORIGIN_BASE: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_origin_base", default=None)
