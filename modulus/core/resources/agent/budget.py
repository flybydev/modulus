# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
import uuid
from collections.abc import Callable, Iterator
from typing import Any, Optional

from modulus.core.invariants import invariant
from modulus.core.resources.human import PausableClock
from modulus.core.resources.llm.prices import money

# A request's max_cost that lifts every max_cost under it, of its flows and their agents (the terminal
# chat's `/budget off`), where None keeps them
NO_LIMIT = float("inf")


class Budget:
    """
    Dollars a request may spend (`max_cost`), with the budgets it's part of: an agent's is inside
    the flow's, and an agent it hands a task to spends from both. Every model call is charged all
    the way up, so a limit anywhere in the chain stops the work under it. A lifted budget (its limit is
    NO_LIMIT, or `lift` was called) has no limit, and neither do the budgets under it.

    One that is `apart` (a brief's, see modulus/core/sessions/brief.py) stands by itself: lifting it leaves the others in force,
    and lifting another leaves it.
    """

    # Whether it counts what model calls cost, what it's a limit of in words, and the setting it comes from
    dollars = True
    what = "budget"
    setting = "max_cost"

    def __init__(self, limit: float | None = None, parent: Optional["Budget"] = None, owner: str = "this request",
                 step: float | None = None, on_raise: Callable[[float], None] | None = None, spent: float = 0.0,
                 apart: bool = False, warn_at: float | None = None):
        self.id = uuid.uuid4().hex
        self.lifted = limit == NO_LIMIT
        self.limit = None if self.lifted else limit
        # What a raise adds: the limit it started with, unless said otherwise. `on_raise` is told the difference
        self.step = step or self.limit or 1.0
        self.on_raise = on_raise
        self.parent = parent
        # Whose limit it is, for the person asked to raise it
        self.owner = owner
        self._spent = spent
        self.apart = apart
        # For one apart: what was spent when the request began, and what a resumed run says it had spent by then (`carry`)
        self.began = spent
        self._carried = 0.0
        # What a resumed run's record said it had spent (`resume`) that its checkpoints haven't brought back yet
        self._known = 0.0
        # The part of the limit from which the agents under it are told that it's near (`nearly_used`)
        self.warn_at = warn_at
        # The agents that had to stop at this limit and haven't finished since, raising it doesn't do that; those of them
        # that stopped in this request, not an earlier one; and what to call when that changed
        self.cut: set[str] = set()
        self.cut_now: set[str] = set()
        self.on_cut: Callable[[], None] | None = None
        self._lock = threading.Lock()
        # One question about a used-up limit at a time, and none after the person said to stop
        self.ask_lock = threading.Lock()
        self.declined = False

    @property
    def spent(self) -> float:
        return self._spent

    @spent.setter
    def spent(self, value: float) -> None:
        self._spent = value

    @staticmethod
    def amount(value: float | None) -> str:
        """A limit or what was spent, in words."""
        return money(value)

    def carry(self, dollars: float) -> None:
        """
        Charge what a resumed run had spent before. A budget apart is kept from one request to the next, so it may have that
        already: only what it lacks is added, as after a crash.
        """
        self.charge(dollars, carried=True)

    def resume(self, dollars: float) -> None:
        """
        Charge what a resumed run's record says it had spent. What its checkpoints `carry` after this is part of that, so
        only what they have beyond it is charged too.
        """
        self.carry(dollars)
        self._known = dollars

    def charge(self, dollars: float, carried: bool = False) -> None:
        invariant(dollars >= 0, "budget charge must not be negative", lambda: f"dollars={dollars}")
        chain: list[tuple[Budget, float]] = []
        budget: Budget | None = self
        while budget is not None:
            if carried and budget._known:
                with budget._lock:
                    covered = min(dollars, budget._known)
                    budget._known -= covered
                dollars -= covered
            if budget.dollars:
                chain.append((budget, dollars))
            budget = budget.parent
        # Charge from root down to self so every ancestor's spent is updated before its child's,
        # guaranteeing parent.spent >= child.spent under concurrent charges.
        for b, dollars in reversed(chain):
            with b._lock:
                before = b.spent
                if carried and b.apart:
                    b._carried += dollars
                    b._spent = max(b._spent, b.began + b._carried)
                else:
                    b._spent += dollars
                invariant(b.spent >= before, "budget spending decreased", lambda b=b, before=before: f"{before} -> {b.spent}")
        parent = chain[1][0] if len(chain) > 1 else None
        if parent is not None:
            invariant(
                parent.spent + 1e-12 >= self.spent,
                "parent budget spending is less than child spending",
                lambda parent=parent: f"parent={parent.spent}, child={self.spent}",
            )

    def _in_force(self) -> Iterator["Budget"]:
        """The budgets whose limits apply, innermost first: those above the outermost lifted one, or all, and those apart."""
        chain: list[Budget] = []
        budget: Budget | None = self
        while budget is not None:
            if budget.lifted and not budget.apart:
                chain = [b for b in chain if b.apart]
            elif not budget.lifted:
                chain.append(budget)
            budget = budget.parent
        return iter(chain)

    def has_limit(self) -> bool:
        """Whether this budget or any enclosing budget has a max_cost limit."""
        return any(b.limit is not None and b.dollars for b in self._in_force())

    def raise_limit(self) -> None:
        """Allow `step` more, on top of what's spent."""
        with self._lock:
            if self.limit is None:
                return
            before = self.limit
            self.limit = max(self.limit, self.spent) + self.step
            added = self.limit - before
        if self.on_raise is not None:
            self.on_raise(added)

    def lift(self) -> None:
        """Drop this budget's limit and every one under it (not those apart), for work that's already running too."""
        self.lifted = True

    def root(self) -> "Budget":
        """The outermost budget of the request this one is part of. One that's apart is its own."""
        root = budget = self
        while not self.apart and budget.parent is not None:
            budget = budget.parent
            if not budget.apart:
                root = budget
        return root

    def nearly_used(self) -> list["Budget"]:
        """The budgets in force that are past their `warn_at`."""
        return [b for b in self._in_force()
                if b.warn_at is not None and b.limit is not None and b.spent >= b.warn_at * b.limit]

    def used_up(self) -> Iterator["Budget"]:
        """The budgets in force that are used up, innermost first."""
        for budget in self._in_force():
            with budget._lock:
                used = budget.limit is not None and budget.spent >= budget.limit
            if used:
                yield budget

    def exceeded(self) -> Optional["Budget"]:
        """The innermost budget that's used up, or None."""
        return next(self.used_up(), None)

    def _chain(self) -> Iterator["Budget"]:
        budget: Budget | None = self
        while budget is not None:
            yield budget
            budget = budget.parent

    def cut_short(self, agent: str, started: bool = True) -> None:
        """
        An agent has to stop: note it at every limit that's used up, not only the one it was asked about. One that couldn't
        even start (`started`) after another had to stop left nothing halfway: the work is finished without it.
        """
        leaves = started or not any(budget.cut for budget in self._chain())
        for budget in self.used_up():
            if leaves:
                budget.cut.add(agent)
            budget.cut_now.add(agent)
            if budget.on_cut is not None:
                budget.on_cut()

    def finished(self, agent: str) -> None:
        """An agent ended by itself, so nothing it was stopped at is open any more."""
        for budget in self._chain():
            if agent in budget.cut | budget.cut_now:
                budget.cut.discard(agent)
                budget.cut_now.discard(agent)
                if budget.on_cut is not None:
                    budget.on_cut()


class TimeBudget(Budget):
    """Minutes of work, on a clock that stands still while the work waits (human.PausableClock), in place of dollars."""

    dollars = False
    what = "working time"
    setting = "max_minutes"

    def __init__(self, clock: PausableClock, limit: float | None = None, spent: float = 0.0, **options: Any):
        super().__init__(limit, spent=spent, **options)
        self.clock = clock

    @property
    def spent(self) -> float:
        return self._spent + self.clock.elapsed() / 60

    @staticmethod
    def amount(value: float | None) -> str:
        minutes = round(value or 0.0, 1)
        return f"{minutes:g} minute{'' if minutes == 1 else 's'}"

