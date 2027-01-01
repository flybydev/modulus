# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Shortening a text for a message, a log or a model. Scrub secrets before shortening: half a key doesn't look like one.
What the terminal draws is cut to its width by `clip` and `clip_cells` in terminal/screen/formatting.py.

And reading the number a person typed, alone or to choose from a list that was shown with numbers.
"""

import json
from collections.abc import Sequence
from typing import TypeVar

T = TypeVar("T")


def clip(text: str, limit: int) -> str:
    """At most `limit` characters, the "..." of a text that was cut included."""
    return text if len(text) <= limit else text[:limit - 3] + "..."


def one_line(text: str, limit: int | None = None) -> str:
    """The text on one line, its line breaks and runs of spaces made single spaces, clipped to `limit`."""
    line = " ".join(text.split())
    return line if limit is None else clip(line, limit)


def start_of(text: str, chars: int) -> str:
    """The first `chars` characters whole, and a "..." after them when there are more."""
    return text if len(text) <= chars else text[:chars] + "..."


def whole_number(typed: str) -> int | None:
    """The number in `typed`, or None. Not by isdigit(): it takes characters like "²", which int() refuses."""
    return int(typed) if typed.isdecimal() else None


def numbered(typed: str, shown: Sequence[T]) -> T | None:
    """The one of `shown` with the number in `typed`, counted from 1. None when it's no number, or none has it."""
    number = whole_number(typed)
    return shown[number - 1] if number is not None and 1 <= number <= len(shown) else None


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


def clip_middle(text: str, limit: int) -> str:
    """Long output with its middle cut: commands put what matters at the start and the end."""
    if len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    return f"{text[:head]}\n[... {len(text) - limit} characters cut ...]\n{text[-tail:]}"
