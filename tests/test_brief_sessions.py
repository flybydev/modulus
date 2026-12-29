# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A brief between two sessions (modulus/core/brief.py): sent with a request, kept over a restart, and what becomes of work
that stopped at one of its limits. The worker is a real chat on its socket; where merging matters, it runs the code flow
against a real repository with scripted models.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import threading
from io import StringIO
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

from modulus.core import messages, protocol, reports, scope, session_bus
from modulus.core.brief import FILES_HEAD, UNREADABLE, Brief, Work, current_brief, with_brief
from modulus.core.parser import TomlParser
from modulus.core.resources.deployment import Deployment
from modulus.core.resources.runtime.terminal import TerminalChat, addressing, reporting
from modulus.core.session_bus import AttachConnection, with_session_context
from modulus.core.sessions import record_session, session_tasks
from tests.fakes import tool_call
from tests.test_merge_gate import (  # noqa: F401
    _flow_branches,
    _git,
    _merge_approval,
    _on_origin,
    _template_home,
    _write_in_worktree,
    gated,
    healthy,
)
from tests.test_outcomes import Gate, boss_chat, soon, worker_chat
from tests.test_reports_to import BOSS, FUNCTIONS, WORKER, running
from tests.test_reports_to import live as live
from tests.test_reports_to import short_home as short_home

OTHER = "oooo55556666"
SWAPPED = "def add(a, b):\n    return b + a\n"
APPROVED = '{"verdict": "approved", "problems": [], "checked": "the diff and its tests"}'


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(reporting, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(reporting, "SETTLE_SECONDS", 0.0)
    monkeypatch.delenv(session_bus.SESSION_ENV, raising=False)      # set when an agent runs the tests
    if FUNCTIONS not in sys.path:
        monkeypatch.syspath_prepend(FUNCTIONS)


async def tool(name, *args, sender=BOSS, **more):
    from code_tools import sessions

    with with_session_context(sender, 1, "/w"):
        return await asyncio.to_thread(getattr(sessions, name), *args, **more)


def deliver(text, brief=None, sender=BOSS):
    connection = AttachConnection(WORKER)
    try:
        with with_session_context(sender, 1, "/w"):
            return connection.send_and_wait(1, text, brief=brief)
    finally:
        connection.close()


def brief_of(chat) -> Any:
    return chat.tasks.tasks[1].brief


def idle(chat):
    return lambda: chat.tasks.tasks[1].status in ("done", "error", "stopped") and not chat.tasks.tasks[1].queued


def spender(seen, cost=0.5):
    """An answer that notes the brief it runs under, and spends some of it."""
    def answer(text, event, _on_event):
        work = current_brief()
        seen.append((text.split("\n")[0], work and work.now.fields()))
        event.budget.charge(cost)
        return "did it"
    return answer


# ----------------------------
# Sent, kept, replaced and ended
# ----------------------------

def test_a_brief_holds_for_later_requests_until_a_new_one_or_a_new_conversation(live):
    seen = []
    chat, (boss, _got) = worker_chat(spender(seen)), boss_chat()

    async def ask(text, **options):
        before = len(seen)
        said = await tool("send_to_session", WORKER, text, **options)
        assert "Error" not in said, said
        assert await soon(lambda: len(seen) > before and idle(chat)())
        return brief_of(chat)

    async def _run():
        async with running(boss), running(chat):
            first = await ask("build it", max_cost=3, max_minutes=60)
            assert await ask("and its docs") is first
            assert first.cost == pytest.approx(1.0)
            assert (await ask("another part", max_minutes=5)).cost == pytest.approx(0.5)
            assert await ask("a new task", fresh=True) is None
            await ask("with limits", max_cost=1, fresh=True)
            chat.handle("/new")
            assert brief_of(chat) is None
    asyncio.run(_run())
    limits = {"max_cost": 3.0, "max_minutes": 60.0}
    assert seen == [("build it", limits), ("and its docs", limits), ("another part", {"max_minutes": 5.0}),
                    ("a new task", None), ("with limits", {"max_cost": 1.0})]


def test_a_brief_with_nothing_the_session_knows_takes_no_limits_away(live):
    seen = []

    async def _run():
        async with running(worker_chat(spender(seen))):
            for text, brief in (("build it", {"max_cost": 3}), ("go on", {"rounds": 5})):
                await asyncio.to_thread(deliver, text, brief)
            assert await soon(lambda: len(seen) == 2)
    asyncio.run(_run())
    assert seen[1] == ("go on", {"max_cost": 3.0})


def test_a_brief_and_what_was_spent_are_there_after_a_restart(live):
    seen = []

    async def _run():
        chat = worker_chat(spender(seen))
        async with running(chat):
            await asyncio.to_thread(deliver, "build it", {"max_cost": 3})
            assert await soon(lambda: seen and idle(chat)())
        again = worker_chat(spender(seen), reports_to="")
        async with running(again):
            assert brief_of(again).cost == pytest.approx(0.5)
            await asyncio.to_thread(deliver, "go on")
            assert await soon(lambda: len(seen) == 2 and idle(again)())
            assert brief_of(again).cost == pytest.approx(1.0)
    asyncio.run(_run())
    assert seen[1] == ("go on", {"max_cost": 3.0})


def test_a_brief_that_waited_with_its_message_comes_with_it_after_a_restart(live):
    seen, gate = [], Gate()

    async def _run():
        first = worker_chat(gate)
        async with running(first):
            await asyncio.to_thread(deliver, "slow one")
            assert await soon(gate.started.is_set)
            await asyncio.to_thread(deliver, "build it", {"max_cost": 3})
        gate.go.set()
        again = worker_chat(spender(seen))
        async with running(again):
            assert await soon(lambda: any(text == "build it" for text, _ in seen))
    asyncio.run(_run())
    assert ("build it", {"max_cost": 3.0}) in seen


def test_the_same_message_given_again_keeps_what_was_spent(live):
    chat = worker_chat()
    task = chat.tasks.tasks[1]
    chat._take_brief(task, Work(Brief(max_cost=3), id="m1"))
    spent = brief_of(chat)
    spent.cost = 2
    chat._take_brief(task, Work(Brief(max_cost=3), id="m1"))
    assert brief_of(chat) is spent
    chat._take_brief(task, Work(Brief(max_cost=3), id="m2"))
    assert brief_of(chat).cost == 0


# ----------------------------
# Who may send one, and what it says
# ----------------------------

@pytest.mark.parametrize("sender", ["", OTHER])
def test_only_the_session_it_reports_to_can_give_a_brief(live, sender):
    seen = []

    async def _run():
        async with running(worker_chat(spender(seen))):
            with pytest.raises(OSError, match="only the session this one reports to"):
                await asyncio.to_thread(deliver, "build it", {"max_cost": 3}, sender)
            with pytest.raises(OSError, match="max_cost"):
                await asyncio.to_thread(deliver, "build it", {"max_cost": "lots"})
            with pytest.raises(OSError, match="not with a command"):
                await asyncio.to_thread(deliver, "/new", {"max_cost": 3})
    asyncio.run(_run())
    assert seen == [] and messages.unsettled(WORKER) == []


def test_a_brief_grants_nothing_and_unknown_fields_are_named(live, tmp_path):
    from modulus.core.resources.human import ask_user

    granted = []

    def answer(_text, _event, _on_event):
        granted.append((scope.current_scope(), ask_user("Push it?", ["yes", "no"])))
        return "done"
    chat = worker_chat(answer)

    async def _run():
        async with running(boss_chat()[0]), running(chat):
            reply = await asyncio.to_thread(deliver, "push it", {"max_cost": 3, "allow": ["git push*"], "scope": "/"})
            assert reply["brief"] == {"ignored": ["allow", "scope"]}
            # It's asked all the same
            assert await soon(lambda: reports.pending(BOSS))
            [asked] = [r for r in reports.pending(BOSS) if r.kind == protocol.QUESTION]
            await tool("answer_session", WORKER, asked.id, "no")
            assert await soon(idle(chat))
            assert "allow" not in json.dumps(brief_of(chat).to_dict())
    asyncio.run(_run())
    assert granted == [(None, "no")]


def test_an_older_session_gets_the_limits_and_the_files_as_text_and_the_sender_is_told(live, monkeypatch):
    seen = []
    monkeypatch.setattr(protocol, "CAPABILITIES", tuple(c for c in protocol.CAPABILITIES if c != protocol.MESSAGE_BRIEF))

    def answer(text, _event, _on_event):
        seen.append(text)
        return "ok"

    async def _run():
        async with running(boss_chat()[0]), running(worker_chat(answer)):
            said = await tool("send_to_session", WORKER, "build it", max_cost=3)
            assert "nothing holds it to them" in said and "older Modulus" in said
            assert await soon(lambda: seen)
            with pytest.raises(OSError, match="can't take a brief"):
                await asyncio.to_thread(deliver, "build it", {"max_cost": 3})
            said = await tool("send_to_session", WORKER, "build it", files=["core/x.py"])
            assert "Its files are only in the text" in said and "nor asks other workers" in said and "older Modulus" in said
            assert await soon(lambda: len(seen) == 2)
    asyncio.run(_run())
    limits, files = seen
    assert limits.startswith("build it\n\nLimits, over all requests of this brief: $3.00")
    assert files.startswith("build it\n\nFiles that are yours in this job: core/x.py")


def test_limits_and_files_are_refused_where_they_mean_nothing(live, tmp_path, monkeypatch):
    seen = []

    async def _run():
        async with running(boss_chat()[0]), running(worker_chat(spender(seen))), \
                running(worker_chat(spender(seen), reports_to="", session=OTHER)):
            for target, text, options, why in (
                    (OTHER, "build it", {"max_cost": 3}, "doesn't report to this one"),
                    (WORKER, "/new", {"max_cost": 3}, "not with a note or a command"),
                    (WORKER, "build it", {"max_minutes": -1}, "max_minutes"),
                    (WORKER, "build it", {"brief_files": ["missing.md"]}, "doesn't exist"),
                    *((WORKER, "build it", {"files": [bad]}, "files") for bad in ("/etc/hosts", "../x.py", "~/x")),
                    (WORKER, "x" * 25_000, {"max_cost": 3}, "more than the 24,576")):
                said = await tool("send_to_session", target, text, **options)
                assert said.startswith("Error") and why in said and "Nothing was sent" in said, said
    asyncio.run(_run())
    assert seen == []


def test_files_go_along_as_text_and_secret_ones_only_with_a_yes(live, repo):
    from modulus.core.resources.human import asking

    seen, asked = [], []
    (repo / "design.md").write_text("Two parsers, one table.\n")
    (repo / ".env").write_text("KEY=1\n")

    def answer(text, _event, _on_event):
        seen.append(text)
        return "ok"

    def no(question, choices):
        asked.append(question)
        return "no"

    async def _run():
        async with running(boss_chat()[0]), running(worker_chat(answer)):
            with asking(no):
                said = await tool("send_to_session", WORKER, "build it", brief_files=[".env"])
                assert "Nothing was sent" in said and "secrets" in asked[0]
                await tool("send_to_session", WORKER, "build it", brief_files=["design.md"])
            assert await soon(lambda: seen)
    asyncio.run(_run())
    assert seen == [f"build it\n\n{FILES_HEAD}\n\n### design.md\n\nTwo parsers, one table."] and len(asked) == 1


# ----------------------------
# A saved brief that can't be read
# ----------------------------

def test_a_saved_brief_that_cant_be_read_is_said_and_holds_back_its_branch(live):
    async def _run():
        chat = worker_chat()
        async with running(chat):
            chat.tasks.tasks[1].brief = Work(Brief(max_cost=3))
            chat._save_session_tasks()
            [item] = session_tasks("code", str(live), chat.conversation)
            assert item["brief"]["max_cost"] == 3
            item["brief"]["spent"] = "lots"
            record_session("code", str(live), chat.conversation, tasks=[item])
            chat._restore_tasks()
            assert "can't be read" in brief_of(chat).hold() and brief_of(chat).now.fields() == {}
        quiet = worker_chat()
        assert addressing.saved_brief(quiet, item) is not None
        assert "The brief that task #1 had can't be read" in " ".join(quiet.console.file.getvalue().split())
    asyncio.run(_run())


def test_a_new_brief_after_one_that_cant_be_read_isnt_called_unreadable(live):
    chat: Any = worker_chat()
    new = Work(Brief(max_cost=3))
    new.follows(Work(Brief(), held=[UNREADABLE]))
    work: Any = addressing.saved_brief(chat, {"id": 1, "brief": new.to_dict()})
    assert work.now.max_cost == 3 and work.hold() and "can't be read" not in chat.console.file.getvalue()


@pytest.mark.parametrize("coordinator", [BOSS, ""])
def test_a_conversation_whose_saved_task_is_gone_is_held_back_in_a_worker(live, coordinator):
    chat = worker_chat(reports_to=coordinator)
    task = chat.tasks.tasks[1]
    addressing.take_up_brief(chat, task, "aaaabbbbcccc")
    assert bool(task.brief and task.brief.hold()) is bool(coordinator)


# ----------------------------
# Work that stopped at a limit
# ----------------------------

class Worker:
    """A worker session that runs the code flow in worktrees of a repository, with its coordinator."""

    def __init__(self, scripted, repo):
        self.script, self.agents = scripted
        self.repo = repo
        config = TomlParser().parse_deployment_text("code", '[terminal.chat]\ninput = "coding"\n[flow.coding]\ninput = "chat"')
        self.deployment = Deployment(config, {"coding": self.script()}, root=repo.parent / "state")
        self.boss, self.got = boss_chat()
        self.chat = self.start()
        self.before = _git(repo, "rev-parse", "HEAD")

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
        assert await soon(lambda: len(self.got) > before and idle(self.chat)()), self.chat.console.file.getvalue()
        return "\n".join(self.got[before:])

    async def ask(self, text, answer="Stop here", **options):
        """Send a request, answer its questions, and return what the coordinator is told of it."""
        before = len(self.got)
        async with self.answering(answer):
            said = await tool("send_to_session", WORKER, text, **options)
            assert "Error" not in said, said
            assert await soon(lambda: any("finished (done)" in one or "failed" in one for one in self.got[before:]))
            return await self.told(before)

    @contextlib.asynccontextmanager
    async def answering(self, answer="Stop here"):
        """Its coordinator answers each question the same."""
        stop = threading.Event()

        def answering():
            from code_tools.sessions import answer_session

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
        return _on_origin(self.repo, "pkg/calc.py") == SWAPPED


@pytest.fixture
def worker(live, gated, healthy, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MODULUS_CWD", str(healthy))
    return Worker(gated, healthy)


def spends(dollars, files=None):
    def reply():
        work = current_brief()
        assert work is not None
        work._budgets["max_cost"].charge(dollars)
        _write_in_worktree(files or {"pkg/calc.py": SWAPPED})
        return tool_call("read_file", path="pkg/calc.py")
    return reply


def test_stopped_work_stays_on_its_branch_until_a_request_says_to_merge_it(worker):
    async def _run():
        async with running(worker.boss), running(worker.chat):
            worker.replies(spends(2), "Half of it")
            told = await worker.ask("@task swap them", max_cost=1)
            assert "Its brief's limit was reached: $1.00" in told and "Not merged: the work stopped at its brief's limit" in told
            [branch] = _flow_branches(worker.repo)
            assert branch in told and 'a request that says "merge it"' in told
            assert _git(worker.repo, "show", f"{branch}:pkg/calc.py") == SWAPPED.strip()

            # A small, unrelated follow-up under a new brief: its own work passes everything, and waits too
            worker.replies(tool_call("write_file", path="pkg/more.py", content="x = 1\n"), "Added x")
            told = await worker.ask("@task add x", max_cost=50)
            assert "Not merged: the work stopped at its brief's limit" in told and "limit was reached" not in told
            assert _on_origin(worker.repo, "pkg/more.py") is None and not worker.merged()
            # The lead was told
            assert "They and what you add stay on the branch" in str(worker.agents["code"].llm.messages[0])

            worker.replies("Nothing to do")
            told = await worker.ask("@task merge it once the tests pass")
            assert "Not merged" in told and _git(worker.repo, "rev-parse", "HEAD") == worker.before

            worker.replies("Merging")
            await worker.ask("@task merge it")
            assert await soon(worker.merged), worker.got[-1]
            assert _on_origin(worker.repo, "pkg/more.py") == "x = 1\n"

            # Nothing is held back of what comes after it
            worker.replies(tool_call("write_file", path="pkg/last.py", content="y = 1\n"), "Added y")
            told = await worker.ask("@task add y")
            assert await soon(lambda: _on_origin(worker.repo, "pkg/last.py") == "y = 1\n"), told
            assert worker.work.hold() == ""
    asyncio.run(_run())


def test_a_merge_that_was_asked_for_and_declined_leaves_the_work_held_back(worker, monkeypatch):
    _merge_approval(monkeypatch, "ask")

    async def _run():
        async with running(worker.boss), running(worker.chat):
            worker.replies(spends(2), "Half of it")
            await worker.ask("@task swap them", max_cost=1)
            worker.replies("Merging")
            told = await worker.ask("@task merge it", answer="keep it on its branch", max_cost=50)
            assert "left on its branch for the person to merge" in told and not worker.merged()

            worker.replies(tool_call("write_file", path="pkg/more.py", content="x = 1\n"), "Added x")
            told = await worker.ask("@task add x", answer="merge")
            assert "Not merged: the work stopped at its brief's limit" in told and not worker.merged()

            worker.replies("Merging")
            told = await worker.ask("@task merge it", answer="merge")
            assert worker.merged(), told
            assert worker.work.hold() == ""
    asyncio.run(_run())


def test_merge_it_merges_also_when_nothing_is_left_of_the_brief(worker):
    async def _run():
        async with running(worker.boss), running(worker.chat):
            worker.replies(spends(2), "Half of it")
            await worker.ask("@task swap them", max_cost=1)
            told = await worker.ask("@task merge it")
            assert await soon(worker.merged), told
    asyncio.run(_run())


def test_a_raise_and_the_stopped_agents_finish_merge_the_work(worker):
    async def _run():
        async with running(worker.boss), running(worker.chat):
            worker.replies(spends(2), "Half of it")
            await worker.ask("@task swap them", max_cost=1)
            assert not worker.merged()
            worker.replies(tool_call("write_file", path="pkg/more.py", content="x = 1\n"), "All of it")
            told = await worker.ask("@task finish it", answer="Raise it by $1.00")
            assert await soon(worker.merged), told
            assert worker.work.now.max_cost == pytest.approx(3) and worker.work.cut == {} and worker.work.hold() == ""
    asyncio.run(_run())


def test_a_request_that_stops_halfway_doesnt_merge_itself(worker):
    async def _run():
        async with running(worker.boss), running(worker.chat):
            worker.replies(spends(2), "Half of it")
            await worker.ask("@task swap them", max_cost=1)
            worker.replies(spends(2, {"pkg/more.py": "x = 1\n"}), "Half of more")
            told = await worker.ask("@task merge it", max_cost=1)
            assert "this request had to stop too" in told and not worker.merged()
    asyncio.run(_run())


def test_a_restart_keeps_stopped_work_held_back(worker):
    saved = []

    def half():
        saved.extend(session_tasks("code", str(worker.repo), worker.chat.conversation))
        return "Half of it"

    async def _run():
        async with running(worker.boss):
            async with running(worker.chat):
                worker.replies(spends(2), half)
                await worker.ask("@task swap them", max_cost=1)
                # Before the step it stopped in was over, so a crash can't lose it
                assert saved[0]["brief"]["cut"] == {"max_cost": ["code"]}
            async with running(worker.start()):
                assert worker.work.cut == {"max_cost": ["code"]}
                worker.replies("Nothing to do")
                told = await worker.ask("@task what now?", max_cost=50)
                assert "Not merged: the work stopped at its brief's limit" in told and not worker.merged()
    asyncio.run(_run())


def test_resume_of_a_run_that_stopped_at_its_briefs_limit_keeps_the_brief_and_stays_unmerged(worker):
    """/resume, from another conversation, of a run that was paused after its lead had to stop."""
    async def _run():
        async with running(worker.boss), running(worker.chat), worker.answering():
            task = worker.chat.tasks.tasks[1]

            def half():
                task.event.cancel.set()     # as Esc does: the run is paused after this step
                return "Half of it"
            worker.replies(spends(2), half)
            assert "Error" not in await tool("send_to_session", WORKER, "@task swap them", max_cost=1)
            assert await soon(lambda: task.status == "stopped" and task.event is None)
            [record] = worker.deployment.run_store.resumable()
            assert worker.work.stopped == "max_cost"

            worker.chat.handle("/new")
            assert worker.work is None
            worker.replies("Half of it")
            await asyncio.to_thread(worker.chat.resume, record.id)
            assert worker.work.now.max_cost == 1 and worker.work.cut == {"max_cost": ["code"]}
            assert not worker.merged() and len(_flow_branches(worker.repo)) == 1
            assert record.id not in [r.id for r in worker.deployment.run_store.resumable()]
    asyncio.run(_run())


# ----------------------------
# What counts as "merge it"
# ----------------------------

@pytest.mark.parametrize("text", [
    "merge it", "Merge it.", "@task merge it", "@quick please merge it now", "Yes, merge it.", "Looks good. Merge it!",
    "ok, go ahead and merge this", "Then merge it", "You can merge the stopped work.", "Yes. Merge it.\n",
    "merge modulus/coding-1 into main", "Merge the branch as it is, please.", "merge it anyway", "Merge everything.",
])
def test_a_plain_request_to_merge_counts(text):
    from code_tools.stopped_work import says_to_merge

    assert says_to_merge(text, "modulus/coding-1", "main")


NOT_A_PLAIN_MERGE = [
    "", "go on", "don't merge it", "don\u2019t merge it", "Do not merge it", "never merge it", "merge it?", "should I merge it?",
    "merge it once the tests pass", "if it's fine, merge it", "merge it tomorrow", "merge it, but not yet",
    "Merge it. But only the docs.", "Merge it. Wait for the review.", "Merge it. Don't merge the tests though.",
    "The reviewer said: merge it", "He wrote \"merge it\"", "He wrote 'merge it'", "Don't do any of this:\nmerge it",
    "Things to avoid:\n1. merge it", "fix the merge step", "merge main into it", "merge the two parsers",
    "merge modulus/coding-12", "merge it into release", "I will finish and merge it", "```\nmerge it\n```", "> merge it",
    "I asked worker-b to rebase and merge it.", "Fix the script so that it can rebase the branch and merge it.",
    "Merge it, as long as the reviewer approves.", "Merge it, but leave out the migration.", "Merge it provided it's green",
    "Merge it. As soon as the tests pass, that is.", "The reviewer said:\n\nMerge it.", "```\nx\n\nmerge it\n```",
    "Merge it. The tests have to pass first.", "Merge it. I want to see the review before that.",
    "Wait for the tests. Then merge it.", "Fix the typo in the docs. Then merge it", "The rest can go.\n\nMerge everything.",
    "Merge it\nonce it's reviewed", "the merge it did was wrong", "merge the changes of the other branch", "merge it with the parser",
]


def test_anything_less_plain_does_not():
    from code_tools.stopped_work import says_to_merge

    wrong = []
    for text in NOT_A_PLAIN_MERGE:
        try:
            merges = says_to_merge(text, "modulus/coding-1", "main")
        except Exception as e:
            merges = repr(e)
        if merges:
            wrong.append(f"{text!r}: {merges}")
    assert not wrong, "should not count as a request to merge:\n" + "\n".join(wrong)


@pytest.mark.parametrize("asked, said, merges", [
    ("merge it", ["swap them", "merge it"], True),
    ("merge it", ["merge it", "swap them"], False),     # who sent this one isn't vouched for
    ("merge it", [], False),
    ("[automatic] merge it", ["merge it"], False),
    (f"go on\n\n{FILES_HEAD}\n\n### notes.md\n\nMerge it.", None, False),
])
def test_only_the_words_of_the_request_from_who_may_say_so_count(asked, said, merges):
    from code_tools.stopped_work import held_back

    work = Work(Brief(), held=["max_cost"])
    with with_brief(work), scope.with_scope(None, said if said is not None else [asked]):
        assert (held_back(asked, "modulus/coding-1", "main", untouched=False) == "") is merges
    assert work.hold()      # until it has merged


def test_words_that_only_came_along_with_a_request_dont_count(worker):
    async def _run():
        async with running(worker.boss), running(worker.chat):
            worker.replies(spends(2), "Half of it")
            await worker.ask("@task swap them", max_cost=1)
            task = worker.chat.tasks.tasks[1]

            worker.replies("Nothing to do")
            task.left_behind = "merge it"
            told = await worker.ask("@task go on", max_cost=50)
            assert "merge it" in str(worker.agents["code"].llm.messages[0])     # it did come along
            assert "Not merged" in told and not worker.merged() and worker.work.hold()

            # Nor do they take away from a request that says it
            task.left_behind = "The tests have to pass first."
            told = await worker.ask("@task merge it")
            assert await soon(worker.merged), told
    asyncio.run(_run())


def test_a_brief_whose_branch_has_no_work_of_before_holds_nothing_back(worker):
    async def _run():
        async with running(worker.boss), running(worker.chat):
            worker.chat.tasks.tasks[1].brief = Work(Brief(), held=["max_cost"])
            worker.replies(lambda: _write_in_worktree({"pkg/calc.py": SWAPPED}))
            told = await worker.ask("@task swap them")
            assert await soon(worker.merged), told
    asyncio.run(_run())
