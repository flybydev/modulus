# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import re
from typing import Dict


_PASTE_PLACEHOLDER_RE = re.compile(r"\[Pasted text #(\d+)[^\]]*\]")
PASTE_MIN_CHARS = 150


class _PasteStore:
    """
    Holds large or multiline pasted blocks behind compact placeholders so pasting code does not
    flood the terminal input box, then expands the placeholders back before sending the prompt.
    """

    def __init__(self) -> None:
        self._items: Dict[int, str] = {}
        self._next_id: int = 1

    def store(self, text: str) -> str:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if "\n" not in normalized and len(normalized) < PASTE_MIN_CHARS:
            return normalized
        pid = self._next_id
        self._next_id += 1
        self._items[pid] = normalized
        if "\n" in normalized:
            lines = normalized.count("\n") + 1
            return f"[Pasted text #{pid} +{lines} lines]"
        return f"[Pasted text #{pid} ({len(normalized)} chars)]"

    def expand(self, text: str) -> str:
        if not self._items or "[Pasted text #" not in text:
            return text
        return _PASTE_PLACEHOLDER_RE.sub(
            lambda m: self._items.get(int(m.group(1)), m.group(0)),
            text,
        )

