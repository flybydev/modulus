# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A manager's jobs: what it hands to its worker, and how often it looks at them."""
import re
import time
from collections import Counter

from modulus.core.sessions import reports
from modulus.core.sessions.bus import list_live_sessions
from tests.support.sessions import BOSS, MANAGER, send, worker_chat
from tests.support.waiting import wait_for

# How often each session has looked at its jobs
LOOKS = Counter()


def read(text):
    """
    A manager reads `text` before it answers. A worker's report comes before its entry says that it's idle, and a model
    takes far longer to answer than that does. One that answers at once has to wait for it.
    """
    told, until = set(re.findall(r"Report from session (\w+), task", text)), time.monotonic() + 10
    while time.monotonic() < until and any(
            e["session_id"] in told and e["tasks"][0].get("state") == "running" for e in list_live_sessions()):
        time.sleep(0.02)


def manager_chat(turns, parts=(), left=lambda: ""):
    """A manager that hands `parts` to its worker, one per request it gets, and says what it was told."""
    parts = list(parts)

    def answer(text, _event, _on_event):
        read(text)
        turns.append(text)
        if parts:
            send(parts.pop(0))
            return "handed out"
        return "all checked"
    chat = worker_chat(answer, reports_to=BOSS, session=MANAGER)
    chat._hook = lambda name: (lambda _session: left()) if name == "job_left" else None
    return chat


async def settled(got, count):
    """`got` has `count` messages, and the manager has nothing to add in several more looks at its jobs."""
    enough = LOOKS[MANAGER] + 5
    assert await wait_for(lambda: LOOKS[MANAGER] >= enough and not reports.pending(BOSS))
    assert len(got) == count, got


def worker_of_manager(answer):
    return worker_chat(answer, reports_to=MANAGER)
