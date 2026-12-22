# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
import uuid
from typing import Optional

from modulus.core.invariants import invariant

# A request's max_cost that lifts its flows' own max_cost (the terminal chat's `/budget off`), where
# None keeps it
NO_LIMIT = float("inf")


class Budget:
    """
    Dollars a request may spend (`max_cost`), with the budgets it's part of: an agent's is inside
    the flow's, and an agent it hands a task to spends from both. Every model call is charged all
    the way up, so a limit anywhere in the chain stops the work under it.
    """

    def __init__(self, limit: float | None = None, parent: Optional["Budget"] = None):
        self.id = uuid.uuid4().hex
        self.limit = limit
        self.parent = parent
        self.spent = 0.0
        self._lock = threading.Lock()

    def charge(self, dollars: float) -> None:
        invariant(dollars >= 0, "budget charge must not be negative", lambda: f"dollars={dollars}")
        chain: list[Budget] = []
        budget: Budget | None = self
        while budget is not None:
            chain.append(budget)
            budget = budget.parent
        # Charge from root down to self so every ancestor's spent is updated before its child's,
        # guaranteeing parent.spent >= child.spent under concurrent charges.
        for b in reversed(chain):
            with b._lock:
                before = b.spent
                b.spent += dollars
                invariant(b.spent >= before, "budget spending decreased", lambda b=b, before=before: f"{before} -> {b.spent}")
        parent = self.parent
        if parent is not None:
            invariant(
                parent.spent + 1e-12 >= self.spent,
                "parent budget spending is less than child spending",
                lambda parent=parent: f"parent={parent.spent}, child={self.spent}",
            )

    def has_limit(self) -> bool:
        """Whether this budget or any enclosing budget has a max_cost limit."""
        budget: Budget | None = self
        while budget is not None:
            if budget.limit is not None:
                return True
            budget = budget.parent
        return False

    def exceeded(self) -> Optional["Budget"]:
        """The innermost budget that's used up, or None."""
        budget = self
        while budget is not None:
            with budget._lock:
                if budget.limit is not None and budget.spent >= budget.limit:
                    return budget
            budget = budget.parent
        return None
