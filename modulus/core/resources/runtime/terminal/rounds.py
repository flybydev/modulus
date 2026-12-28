# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The answers a request gave before its last one, for the session this one reports to (outcomes.py). A flow that goes round
a loop (the review asked for changes, the tests failed) ends with its last answer only, which often says no more than
what was put right.

Which steps of a run gave an answer, only its flow knows: the chat's `rounds` function is given the run's trace, and
returns every round's answer, the last one's too, as `{"answer": ..., "why": what sent it back}`, with `cut_short` (a key
of the agent package's CUT_SHORT) when the agent had to stop before it was finished. Its `risks` function is
given the same, and returns what the run left open, as short texts. Nothing that goes wrong with either may keep the
outcome from being told.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any, TypeVar

from modulus.core.crash import scrub_secrets
from modulus.core.resources.agent import CUT_SHORT

# The room for all the earlier answers together, in bytes as JSON, when the outcome has that much left
MAX_EARLIER_BYTES = 12 * 1024
# How long the outcome waits for the flow's function
ROUNDS_SECONDS = 2.0
MAX_WHY_CHARS = 200
MAX_RISKS = 10
MAX_RISK_CHARS = 300
# An answer that would be cut to less than this is left out
_LEAST_BYTES = 200
# What the note that an answer was cut takes
_NOTE_BYTES = 80

T = TypeVar("T")


@dataclass(frozen=True)
class Round:
    round: int
    answer: str
    # What sent it back for another round, "" when nothing did or it isn't known
    why: str = ""
    # Why its agent had to stop before it was finished, "" when it ended by itself
    cut_short: str = ""

    def data(self) -> dict[str, Any]:
        said = asdict(self)
        return said if self.cut_short else {key: value for key, value in said.items() if key != "cut_short"}


def json_size(text: str) -> int:
    """The bytes a text takes inside a JSON string."""
    return len(json.dumps(text)) - 2


def cut_to(text: str, room: int) -> str:
    """`text`, or as much of its start as fits in `room` bytes of JSON, saying that it was cut."""
    if len(json.dumps(text)) <= room:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if len(json.dumps(text[:middle])) <= room else (low, middle - 1)
    return f"{text[:low]}\n[cut here: the first {low} of {len(text)} characters]"


def read_rounds(said: Any) -> list[Round]:
    if not isinstance(said, list) or not all(isinstance(one, dict) and isinstance(one.get("answer"), str) for one in said):
        raise ValueError("it didn't return a list of {\"answer\", \"why\"}")
    return [Round(n, one["answer"].strip(), " ".join(str(one.get("why") or "").split())[:MAX_WHY_CHARS],
                  _reason(one.get("cut_short"))) for n, one in enumerate(said, 1)]


def _reason(said: Any) -> str:
    return said if isinstance(said, str) and said in CUT_SHORT else ""


def last_agent_cut(trace: list[dict[str, Any]]) -> str:
    """Why the last agent in a run's trace had to stop before it was finished, "" when it ended by itself."""
    return _last_agent_cut(trace) or ""


def _last_agent_cut(trace: list[dict[str, Any]]) -> str | None:
    """The same, but None when no agent is in the trace: one before these steps may be the last."""
    for entry in reversed(trace):
        if steps := entry.get("steps") or entry.get("trace"):
            cut = _last_agent_cut(steps)
            if cut is not None:
                return cut
        elif entry.get("agent"):
            return _reason(entry.get("cut_short"))
    return None


def cut_short(rounds: list[Round], trace: list[dict[str, Any]]) -> str:
    """
    Why the agent that gave a request's answer had to stop before it was finished, or "". Agents that come after it (a
    reviewer, one that writes the commit message) don't count, and only the flow's `rounds` tells them apart.
    """
    return rounds[-1].cut_short if rounds else last_agent_cut(trace)


def read_risks(said: Any) -> list[str]:
    """One line each, without secrets, and how many more there are when it's a long list."""
    if not isinstance(said, list) or not all(isinstance(one, str) for one in said):
        raise ValueError("it didn't return a list of texts")
    risks = [line for one in said if (line := " ".join(scrub_secrets(one).split()))]
    risks = [one if len(one) <= MAX_RISK_CHARS else f"{one[:MAX_RISK_CHARS - 3]}..." for one in risks]
    over = len(risks) - MAX_RISKS
    return risks if over <= 0 else [*risks[:MAX_RISKS], f"and {over} more"]


def ask_flow(hook: Callable[[], Any], trace: list[dict[str, Any]], seconds: float | None = None,
             read: Callable[[Any], list[T]] = read_rounds) -> tuple[list[T], str]:
    """
    What the function `hook()` returns (None: the flow has none) says of a run, as `read` makes of it, and "". Nothing,
    and why, when it fails or isn't done in time.
    """
    found: list[T] = []
    failed: list[BaseException] = []

    def work() -> None:
        try:
            function = hook()
            if function is not None:
                found.extend(read(function(trace)))
        except BaseException as exc:
            failed.append(exc)

    limit = ROUNDS_SECONDS if seconds is None else seconds
    thread = threading.Thread(target=work, name="rounds", daemon=True)
    thread.start()
    thread.join(limit)
    if thread.is_alive():
        return [], f"it took more than {limit:g}s"
    if failed:
        return [], scrub_secrets(f"{type(failed[0]).__name__}: {failed[0]}")
    return found, ""


def earlier(rounds: list[Round], result: str) -> list[Round]:
    """The rounds whose answer the outcome doesn't have already: without the last one, when `result` holds it."""
    rounds = [replace(one, answer=scrub_secrets(one.answer), why=scrub_secrets(one.why)) for one in rounds]
    return rounds[:-1] if rounds and rounds[-1].answer in scrub_secrets(result) else rounds


def _render(rounds: list[Round], status: str, total: int) -> str:
    if status == "done":
        parts = ["Earlier answers in this request, oldest first. Later rounds may have corrected them; the result above is "
                 "the current state."]
    else:
        ended = "failed" if status == "error" else "was stopped"
        parts = [f"Answers from before it {ended}, oldest first. A later one may have corrected an earlier one, and the "
                 f"work may have gone on after the last."]
    for one in rounds:
        which = f"Round {one.round}{f' of {total}' if status == 'done' else ''}"
        parts.append(f"{which}{f', then {one.why}' if one.why else ''}:\n{one.answer}")
    return "\n\n".join(parts)


def _cut(answer: str, room: int) -> str:
    left_out = f"[left out here: an answer of {len(answer)} characters]"
    if room >= _LEAST_BYTES:
        return cut_to(answer, room)
    return left_out if len(left_out) < json_size(answer) else answer


def told(rounds: list[Round], status: str, total: int, room: int) -> tuple[str, list[dict[str, Any]]]:
    """
    The earlier answers in words, in at most `room` bytes of JSON, and the same as data. When they don't fit, the middle
    ones are cut first, then the first one, and last the one from right before a request without a result ended.
    """
    if not rounds:
        return "", []
    room = min(room, MAX_EARLIER_BYTES)
    kept, last = list(rounds), len(rounds) - 1
    order = [*range(1, len(kept)), 0] if status == "done" else [*range(1, last), 0, *([last] if last else [])]
    for n in order:
        over = json_size(_render(kept, status, total)) - room
        if over <= 0:
            break
        answer = kept[n].answer
        kept[n] = replace(kept[n], answer=_cut(answer, json_size(answer) - over - _NOTE_BYTES))
    text = _render(kept, status, total)
    if json_size(text) <= room:
        return text, [one.data() for one in kept]
    text = f"Earlier answers in this request were left out, for lack of room: {len(rounds)}."
    return (text if json_size(text) <= room else ""), []
