# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
from typing import Optional

from modulus.core.invariants import invariant


class Budget:
    """
    Dollars a request may spend (`max_cost`), with the budgets it's part of: an agent's is inside
    the flow's, and an agent it hands a task to spends from both. Every model call is charged all
    the way up, so a limit anywhere in the chain stops the work under it.
    """

    def __init__(self, limit: float | None = None, parent: Optional["Budget"] = None):
        self.limit = limit
        self.parent = parent
        self.spent = 0.0
        self._lock = threading.Lock()

    def charge(self, dollars: float) -> None:
        invariant(dollars >= 0, f"budget charge must not be negative ({dollars})")
        budget = self
        while budget is not None:
            with budget._lock:
                before = budget.spent
                budget.spent += dollars
                invariant(budget.spent >= before, f"budget spending decreased ({before} -> {budget.spent})")
            budget = budget.parent
        if self.parent is not None:
            invariant(
                self.parent.spent + 1e-12 >= self.spent,
                f"parent budget spending ({self.parent.spent}) is less than child spending ({self.spent})",
            )

    def exceeded(self) -> Optional["Budget"]:
        """The innermost budget that's used up, or None."""
        budget = self
        while budget is not None:
            with budget._lock:
                if budget.limit is not None and budget.spent >= budget.limit:
                    return budget
            budget = budget.parent
        return None
