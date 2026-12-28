# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The automatic messages of a task that came while its automatic turns were paused at a limit.

They wait here rather than in the task's queue, where they would count as work it has to do. The chat puts them in the
queue once the limit allows (`release_held`), or gives them along with the person's next request (`run_request`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from modulus.core.resources.inbox import AUTOMATIC_PREFIX, SESSION_MESSAGE_PREFIX

# More different ones than this, and the oldest wake-ups go
MAX_HELD = 20

_MATCHED = re.compile(re.escape(AUTOMATIC_PREFIX) + r" background \S+ \(.*?\) matched /.*/(?= \(\d+ match)")
_OVERDUE = re.compile(r" \(overdue by \w+, modulus was closed\)$")


def _kind(text: str) -> str:
    """What is the same for two wake-ups of which only the last matters: a timer's note, or a command and its pattern."""
    found = _MATCHED.match(text)
    return found.group() if found else _OVERDUE.sub("", text)


def _is_message(text: str) -> bool:
    """From another session, with a file of its own that says how it stands (sent.py): it stays a message by itself."""
    return text.startswith(SESSION_MESSAGE_PREFIX)


@dataclass
class Held:
    # The messages, and how many came of each one's kind
    items: list[tuple[str, int]] = field(default_factory=list)
    left_out: int = 0

    def __bool__(self) -> bool:
        return bool(self.items)

    def add(self, text: str) -> None:
        times = 1
        if not _is_message(text):
            for i, (one, count) in enumerate(self.items):
                if not _is_message(one) and _kind(one) == _kind(text):
                    del self.items[i]
                    times = count + 1
                    break
        self.items.append((text, times))
        wakeups = [item for item in self.items if not _is_message(item[0])]
        if len(wakeups) > MAX_HELD:
            self.items.remove(wakeups[0])
            self.left_out += 1

    def remove(self, text: str) -> bool:
        """Take one back out that no longer matters. False when it isn't here."""
        # Two messages can say the same: this very one, if it's here
        at = next((i for i, item in enumerate(self.items) if item[0] is text),
                  next((i for i, item in enumerate(self.items) if item[0] == text), None))
        if at is not None:
            del self.items[at]
        return at is not None

    def messages(self) -> list[str]:
        return [text for text, _ in self.items if _is_message(text)]

    def take(self) -> tuple[str, list[str]]:
        """All of them, which are gone from here then: the wake-ups as one text ("" without any), and the messages."""
        messages = self.messages()
        wakeups = [text + (f"\n(This came {times} times while automatic turns were paused; it's the last one.)"
                           if times > 1 else "") for text, times in self.items if not _is_message(text)]
        if self.left_out:
            wakeups.insert(0, f"({self.left_out} earlier ones were left out.)")
        self.items, self.left_out = [], 0
        return "\n\n".join(wakeups), messages

    def data(self) -> list[dict[str, Any]]:
        """The wake-ups, to be saved with the task. The messages have their files."""
        return [*([{"left_out": self.left_out}] if self.left_out else []),
                *({"text": str(text), "times": times} for text, times in self.items if not _is_message(text))]

    def load(self, saved: Any) -> None:
        for item in saved if isinstance(saved, list) else []:
            if isinstance(item, dict) and isinstance(item.get("text"), str) and isinstance(item.get("times"), int):
                self.items.append((item["text"], item["times"]))
            elif isinstance(item, dict) and isinstance(item.get("left_out"), int):
                self.left_out += item["left_out"]
