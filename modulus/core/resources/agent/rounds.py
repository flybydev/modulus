# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
How many rounds of tool calls a request may still make. The model is told before they run out, and before a budget does, so
that it can finish what matters most.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from modulus.core.resources.agent.run import AgentRun

# How many rounds of tool calls before its limit an agent is told of it (fewer when the limit is under
# LONG_ITER), and again at the last one
ROUNDS_AHEAD = 5
ROUNDS_AHEAD_SHORT = 2
LONG_ITER = 25
ROUNDS_NOTE = ("\n\n[modulus: {left} left for this request, then your tools are switched off and you have to answer. Finish "
               "what matters most, and say in your answer what is still open or wasn't checked.]")
# The most rounds an agent gets each time it goes on at its limit (`continue_at_limit`): with a high limit of its own,
# nothing else might stop it, because a subscription's calls cost nothing
CONTINUE_ROUNDS = 80
CONTINUE_NOTE = ("\n\n[modulus: you reached your limit of {used} rounds of tool calls, and go on with {more} more ({which}). "
                 "If the work is done, answer now; otherwise carry on with what's left.]")
LIMIT_NOTE = ("\n\n[modulus: {spent} of the {limit} ({what}) of {owner} is used. At the limit it's asked whether you may go on, "
              "and your tools can be switched off. Finish what matters most, and say in your answer what is still open.]")


class Rounds:
    """The rounds of one request: those it used, and its limit, which goes up when it may go on there (`continue_at_limit`)."""

    def __init__(self, limit: int):
        self.limit = self._own_limit = limit
        self.used = 0
        self._continued = 0
        # The budgets the model was told are nearly used up, with the limit each had then: one that was raised is told again
        self._near: set[tuple[str, float | None]] = set()

    def take(self, run: "AgentRun") -> bool:
        """Take the next round, telling the model what is about to run out. False: there is none left."""
        agent = run.agent
        if self.used >= self.limit:
            if not self.used or self._continued >= agent.continue_at_limit:
                return False
            self._go_on(run)
        elif self.used and self._continued >= agent.continue_at_limit:
            left = self.limit - self.used
            if left in (1, ROUNDS_AHEAD if self._own_limit >= LONG_ITER else ROUNDS_AHEAD_SHORT):
                run.tell(ROUNDS_NOTE.format(
                    left="1 round of tool calls is" if left == 1 else f"{left} rounds of tool calls are"))
        for budget in agent.budget.nearly_used() if self.used else ():
            if (budget.id, budget.limit) not in self._near:
                self._near.add((budget.id, budget.limit))
                run.tell(LIMIT_NOTE.format(spent=budget.amount(budget.spent), limit=budget.amount(budget.limit),
                                           what=budget.what, owner=budget.owner))
        self.used += 1
        return True

    def _go_on(self, run: "AgentRun") -> None:
        agent = run.agent
        self._continued += 1
        more = min(self._own_limit, CONTINUE_ROUNDS)
        self.limit += more
        which = f"{self._continued} of {agent.continue_at_limit}"
        run.warn(f"{agent.name} reached its limit of {self.used} rounds of tool calls with work open: it goes on with "
                 f"{more} more ({which})")
        run.tell(CONTINUE_NOTE.format(used=self.used, more=more, which=which))
