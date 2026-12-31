# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Workers with a brief: the files and limits they were given."""
import asyncio
import contextlib
import threading
from io import StringIO
from types import SimpleNamespace
from typing import Any

import pytest
from code_tools.coordination import sessions
from code_tools.coordination.sessions import answer_session
from rich.console import Console

from modulus.core.serving.deployment import Deployment
from modulus.core.sessions import bus, protocol, reports
from modulus.core.sessions.bus import with_session_context
from modulus.terminal import TerminalChat
from modulus.terminal.sessions import reporting
from tests.support.coding_flow import APPROVED
from tests.support.deployments import parse_deployment
from tests.support.git_repos import content_on_origin, git
from tests.support.sessions import BOSS, WORKER, boss_chat
from tests.support.waiting import wait_for

OTHER = "oooo55556666"
SWAPPED = "def add(a, b):\n    return b + a\n"


def idle(chat):
    return lambda: chat.tasks.tasks[1].status in ("done", "error", "stopped") and not chat.tasks.tasks[1].queued


async def session_tool(name, *args, sender=BOSS, **more):
    with with_session_context(sender, 1, "/w"):
        return await asyncio.to_thread(getattr(sessions, name), *args, **more)


def brief_of(chat) -> Any:
    return chat.tasks.tasks[1].brief


class BriefedWorker:
    """A worker session that runs the code flow in worktrees of a repository, with its coordinator."""

    def __init__(self, scripted, repo):
        self.script, self.agents = scripted
        self.repo = repo
        config = parse_deployment("code", '[terminal.chat]\ninput = "coding"\n[flow.coding]\ninput = "chat"')
        self.deployment = Deployment(config, {"coding": self.script()}, root=repo.parent / "state")
        self.boss, self.got = boss_chat()
        self.chat = self.start()
        self.before = git(repo, "rev-parse", "HEAD")

    def start(self):
        chat = TerminalChat(SimpleNamespace(deployment=self.deployment), "chat", session_id=WORKER,
                            console=Console(file=StringIO(), width=100))
        chat.reports_to = BOSS
        self.chat = chat
        return chat

    @property
    def work(self) -> Any:
        return brief_of(self.chat)

    async def told(self, before):
        assert await wait_for(lambda: len(self.got) > before and idle(self.chat)()), self.chat.console.file.getvalue()
        return "\n".join(self.got[before:])

    async def ask(self, text, answer="Stop here", **options):
        """Send a request, answer its questions, and return what the coordinator is told of it."""
        before = len(self.got)
        async with self.answering(answer):
            said = await session_tool("send_to_session", WORKER, text, **options)
            assert "Error" not in said, said
            assert await wait_for(lambda: any("finished (done)" in one or "failed" in one for one in self.got[before:]))
            return await self.told(before)

    @contextlib.asynccontextmanager
    async def answering(self, answer="Stop here"):
        """Its coordinator answers each question the same."""
        stop = threading.Event()

        def answering():
            answered = set()
            while not stop.wait(0.05):
                for one in reports.pending(BOSS):
                    if one.kind == protocol.QUESTION and one.id not in answered:
                        answered.add(one.id)
                        with with_session_context(BOSS, 1, "/w"):
                            answer_session(WORKER, one.id, answer)
        helper = threading.Thread(target=answering, daemon=True)
        helper.start()
        try:
            yield
        finally:
            stop.set()
            await asyncio.to_thread(helper.join, 5)

    def replies(self, *code):
        self.script(code=list(code), code_review=[APPROVED], code_commit=["Swap the operands"])

    def merged(self):
        return content_on_origin(self.repo, "pkg/calc.py") == SWAPPED


@pytest.fixture
def briefed_worker(live, gated, healthy, monkeypatch):
    monkeypatch.setenv("MODULUS_CWD", str(healthy))
    return BriefedWorker(gated, healthy)


@pytest.fixture
def quick_briefs(monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.0)
    monkeypatch.delenv(bus.SESSION_ENV, raising=False)      # set when an agent runs the tests
