# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
import uuid
from collections.abc import Callable, Iterator
from typing import Optional

from modulus.core.invariants import invariant

# A request's max_cost that lifts every max_cost under it, of its flows and their agents (the terminal
# chat's `/budget off`), where None keeps them
NO_LIMIT = float("inf")


class Budget:
    """
    Dollars a request may spend (`max_cost`), with the budgets it's part of: an agent's is inside
    the flow's, and an agent it hands a task to spends from both. Every model call is charged all
    the way up, so a limit anywhere in the chain stops the work under it. A lifted budget (its limit is
    NO_LIMIT, or `lift` was called) has no limit, and neither do the budgets under it.
    """

    def __init__(self, limit: float | None = None, parent: Optional["Budget"] = None, owner: str = "this request",
                 step: float | None = None, on_raise: Callable[[float], None] | None = None):
        self.id = uuid.uuid4().hex
        self.lifted = limit == NO_LIMIT
        self.limit = None if self.lifted else limit
        # What a raise adds: the limit it started with, unless said otherwise. `on_raise` is told the difference
        self.step = step or self.limit or 1.0
        self.on_raise = on_raise
        self.parent = parent
        # Whose limit it is, for the person asked to raise it
        self.owner = owner
        self.spent = 0.0
        self._lock = threading.Lock()
        # One question about a used-up limit at a time, and none after the person said to stop
        self.ask_lock = threading.Lock()
        self.declined = False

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

    def _in_force(self) -> Iterator["Budget"]:
        """The budgets whose limits apply, innermost first: those above the outermost lifted one, or all."""
        chain: list[Budget] = []
        budget: Budget | None = self
        while budget is not None:
            if budget.lifted:
                chain.clear()
            else:
                chain.append(budget)
            budget = budget.parent
        return iter(chain)

    def has_limit(self) -> bool:
        """Whether this budget or any enclosing budget has a max_cost limit."""
        return any(b.limit is not None for b in self._in_force())

    def raise_limit(self) -> None:
        """Allow `step` dollars more, on top of what's spent."""
        with self._lock:
            if self.limit is None:
                return
            before = self.limit
            self.limit = max(self.limit, self.spent) + self.step
            added = self.limit - before
        if self.on_raise is not None:
            self.on_raise(added)

    def lift(self) -> None:
        """Drop this budget's limit and every one under it, for work that's already running too."""
        self.lifted = True

    def root(self) -> "Budget":
        budget = self
        while budget.parent is not None:
            budget = budget.parent
        return budget

    def exceeded(self) -> Optional["Budget"]:
        """The innermost budget that's used up, or None."""
        for budget in self._in_force():
            with budget._lock:
                if budget.limit is not None and budget.spent >= budget.limit:
                    return budget
        return None
