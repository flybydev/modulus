# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What an agent is told along with its newest tool results, rather than in a message of its own: the request once more after
the conversation was shortened, and other sessions' questions and notes that came while it worked. A provider that starts over
(Claude Code, claude_code_llm.py) gets results it hasn't seen cut, so both know how to leave them again.
"""

from __future__ import annotations

from collections.abc import Callable, Container
from typing import Any

from modulus.core.resources.human import questions_for
from modulus.core.resources.llm.messages import Message, ToolResult

# After a provider shortened the conversation it keeps itself (LLMResponse.compacted): its summary doesn't hold the request
# word for word
RESTATED = "[modulus: the conversation was shortened, so "
RESTATED_NOTE = ("\n\n" + RESTATED + "what you were asked for in this request follows again, "
                 "word for word. It isn't a new request: carry on where you were.]\n\n{asked}")
# Before what the person added at the same time
RESTATED_NEW = "\n\n[modulus: and this is new:]\n\n"
# The most of it that's given again (characters): a full search result (MAX_SEARCH_CHARS in code_tools/editing/files.py) has to fit
# with it in what Claude Code is given whole (claude_code_llm._fit). Questions wait a round when it's given again
RESTATED_CHARS = 9_000


class Questions:
    """Other sessions' questions and notes, whole or not at all: they're shown only once the model has replied to them."""

    def __init__(self) -> None:
        # The result they went with, as it was without them, and what to call once they're read
        self._added: tuple[ToolResult, str, Callable[[], str]] | None = None

    def add(self, results: list[ToolResult], llm: Any, tools: Container[str]) -> None:
        """
        Put those that wait after the newest results, unless the model would get these cut, or has some already that it
        hasn't replied to. Without results, the next call is a message's, for which a provider can start over.
        """
        if not results or not getattr(llm, "takes_whole", lambda results: True)(results):
            self.take_back()
        elif self._added is None and (waiting := questions_for(tools)) is not None:
            text, shown = waiting
            self._added = (results[-1], results[-1].content, shown)
            results[-1].unread = "\n\n" + text
            results[-1].content += results[-1].unread

    def take_back(self) -> None:
        """The model may not get them whole any more, and hasn't replied to them: they wait for a later round."""
        if self._added is not None:
            result, result.content, _ = self._added
            result.unread, self._added = "", None

    def read(self) -> str:
        """The model has replied to them. Gives the notes among them, for who watches."""
        if self._added is None:
            return ""
        (result, _, shown), self._added = self._added, None
        result.unread = ""
        return shown()


def _asked(messages: list[Message]) -> str:
    """What a request was asked: its own message and what was added while it ran, the middle left out when it's too long."""
    said = (m.content.partition(RESTATED_NEW)[2] if m.content.startswith(RESTATED) else m.content
            for m in messages if m.role == "user")
    text = "\n\n".join(s for s in said if s)
    if len(text) <= RESTATED_CHARS:
        return text
    keep = RESTATED_CHARS // 2
    return f"{text[:keep]}\n\n[... {len(text) - 2 * keep} characters left out here]\n\n{text[-keep:]}"


def give_again(messages: list[Message], start: int) -> None:
    """
    Put what the request (from `start` on) was asked with the newest message: after its tool results, or before what the
    person says in it, which stays last. A copy that went with the tool results before that message moves there: a
    provider that starts over gets long results cut.
    """
    newest = messages[-1]
    if newest.role == "tool":
        newest.tool_results[-1].content += RESTATED_NOTE.format(asked=_asked(messages[start:]))
        return
    if newest.content.startswith(RESTATED):
        return
    for result in messages[-2].tool_results[-1:]:
        before, found, _ = result.content.rpartition("\n\n" + RESTATED)
        result.content = before if found else result.content
    again = RESTATED_NOTE.format(asked=_asked(messages[start:-1])).strip()
    newest.content = again + (RESTATED_NEW + newest.content if newest.content else "")
