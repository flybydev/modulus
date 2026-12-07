# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
from typing import Optional


class Budget:
    """
    Dollars a request may spend (`max_cost`), with the budgets it's part of: an agent's is inside
    the flow's, and an agent it hands a task to spends from both. Every model call is charged all
    the way up, so a limit anywhere in the chain stops the work under it.
    """

    def __init__(self, limit: Optional[float] = None, parent: Optional["Budget"] = None):
        self.limit = limit
        self.parent = parent
        self.spent = 0.0
        self._lock = threading.Lock()

    def charge(self, dollars: float) -> None:
        budget = self
        while budget is not None:
            with budget._lock:
                budget.spent += dollars
            budget = budget.parent

    def exceeded(self) -> Optional["Budget"]:
        """The innermost budget that's used up, or None."""
        budget = self
        while budget is not None:
            with budget._lock:
                if budget.limit is not None and budget.spent >= budget.limit:
                    return budget
            budget = budget.parent
        return None
