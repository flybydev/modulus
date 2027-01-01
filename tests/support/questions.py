# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Questions a worker's request asks, and the coordinator or person who answers them."""
import asyncio

from modulus.core.resources.human import NoOneToAsk, ask_user, is_unattended
from modulus.core.sessions import reports
from tests.support.sessions import BOSS, chat_as


def answer_here(chat, answer):
    """The person answers in the chat's own pane."""
    assert chat._textual_app._resolve_pending_question(answer)


def ask(chat, text="go"):
    chat._textual_app._dispatch_text(text, task=chat.tasks.current)


def asker(answers, *questions, **options):
    """A worker whose request asks these questions, one after the other."""
    def respond(text):
        for question in questions:
            try:
                answers.append(ask_user(question, **options))
            except NoOneToAsk:
                break       # the chat closed
        return "done"
    return respond


def coordinator(turns, act=None):
    """A coordinator that notes each turn's message, and whether it was an unattended one, then acts."""
    def respond(text):
        turns.append((text, is_unattended()))
        if act is not None:
            act(text)
        return "ok"
    return chat_as(BOSS, None, respond)


def pending_ids():
    return [r.id for r in reports.pending(BOSS)]


def the_question(chat):
    return chat.tasks.current.questions[0]


async def quiet(turns, count, seconds=0.8):
    """No turn beyond `count` comes, also after a while."""
    await asyncio.sleep(seconds)
    assert len(turns) == count, [text for text, _ in turns]
