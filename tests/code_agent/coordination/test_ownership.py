# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The `files` of a brief (code_tools/coordination/ownership.py): what a worker is asked about before it edits another's, when a file is
free again, and what the coordinator is told. The workers are real chats on their sockets.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from code_tools import state
from code_tools.approvals import permissions
from code_tools.coordination.ownership import matcher
from code_tools.coordination.sessions import answer_session
from code_tools.editing.files import edit_file, read_file, write_file

from modulus.core.git import merge_queue
from modulus.core.sessions import bus, protocol, reports
from modulus.core.sessions.brief import MAX_OUTSIDE, Brief, Work
from tests.support.briefs import SWAPPED, idle, session_tool
from tests.support.coding_flow import write_in_worktree
from tests.support.fakes import tool_call
from tests.support.git_repos import content_on_origin, git
from tests.support.sessions import (
    BOSS,
    OTHER,
    WORKER,
    Gate,
    boss_chat,
    entry_of,
    running,
    worker_chat,
)
from tests.support.waiting import wait_for

pytestmark = pytest.mark.usefixtures("quick_briefs")


@pytest.fixture
def shared(live, repo, monkeypatch):
    """A repository that all sessions of a test work in."""
    monkeypatch.setenv("MODULUS_CWD", str(repo))
    state.approved_keys.clear()
    git(repo, "config", "user.email", "t@example.com")
    (repo / ".gitignore").write_text("build/\n")
    (repo / "core").mkdir()
    for name in ("core/x.py", "core/y.py", "docs.md"):
        (repo / name).write_text("old\n")
    (repo / "build").mkdir()
    (repo / "build" / "out.txt").write_text("old\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Files")
    return repo


class Editor:
    """A worker that edits the file a request names, beside another one that has files of its own."""

    def __init__(self, repo):
        self.repo, self.gate, self.asked = repo, Gate(), []
        self.boss, _ = boss_chat()
        self.owner, self.chat = worker_chat(self.gate, session=OTHER), worker_chat(self._edit)
        self.said = ""

    def _edit(self, text, _event, _on_event):
        path = text.split()[1]
        try:
            self.said = str(write_file(path, "new\n") if not (self.repo / path).exists() else edit_file(path, "old", "new"))
        except ValueError as exc:
            self.said = f"refused: {exc}"
        return self.said

    async def give(self, *files, **options):
        """Give the other worker files, in a request that goes on until the gate opens."""
        said = await session_tool("send_to_session", OTHER, "own them", files=list(files), **options)
        assert "Error" not in said, said
        assert await wait_for(self.gate.started.is_set)
        return said

    async def edit(self, path, answer="no", **options):
        """Have the first worker edit a file. The questions it asked meanwhile, each answered with `answer`."""
        self.said, asked = "", []
        said = await session_tool("send_to_session", WORKER, f"edit {path}", **options)
        assert "Error" not in said, said

        def over():
            for one in reports.pending(BOSS):
                if one.kind == protocol.QUESTION and one.id not in self.asked:
                    self.asked.append(one.id)
                    asked.append(one.text)

                    with bus.with_session_context(BOSS, 1, "/w"):
                        answer_session(WORKER, one.id, answer)
            return self.said and idle(self.chat)()
        assert await wait_for(over)
        return asked

    def text(self, path):
        return (self.repo / path).read_text()

    def reset(self, path):
        (self.repo / path).write_text("old\n")
        state.files_read.clear()


# ----------------------------
# The question before an edit
# ----------------------------

@pytest.mark.parametrize("mode", ["ask", "allow"])
def test_another_workers_file_is_asked_about_in_every_mode_and_a_no_leaves_it(shared, monkeypatch, mode):
    monkeypatch.setenv("CODE_APPROVALS", mode)
    # Broad rules were written for commands and folders
    monkeypatch.setattr(permissions, "rules_in_force", lambda own=False: (["*", f"write: {shared}"], []))
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            await two.give("core/*.py")
            [question] = await two.edit("core/x.py")
            assert f"core/x.py belongs to worker {OTHER}" in question and "+new" in question
            assert two.text("core/x.py") == "old\n" and two.said.startswith("refused") and "declined" in two.said
            [_] = await two.edit("core/new/../new.py")
            assert not (shared / "core" / "new.py").exists()
            [_] = await two.edit("core/x.py", answer="yes")
            assert two.text("core/x.py") == "new\n"
            # A yes was for that one edit
            two.reset("core/x.py")
            assert len(await two.edit("core/x.py")) == 1
            two.gate.go.set()
    asyncio.run(_run())


def test_a_no_to_a_new_file_makes_no_folder_for_it(shared):
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            await two.give("extra")
            assert len(await two.edit("extra/deep/new.py")) == 1
            assert not (shared / "extra").exists()
            two.gate.go.set()
    asyncio.run(_run())


def test_own_shared_unowned_and_ignored_files_arent_asked_about(shared):
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            await two.give("core", "build/**")
            assert await two.edit("core/x.py", files=["core/x.py"]) == []
            assert await two.edit("docs.md") == []
            assert await two.edit("build/out.txt") == []
            assert [two.text(name) for name in ("core/x.py", "docs.md", "build/out.txt")] == ["new\n"] * 3
            # Its own files allow it nothing with the rest
            assert len(await two.edit("core/y.py")) == 1
            two.gate.go.set()
    asyncio.run(_run())


def test_a_file_named_by_a_link_is_asked_about_under_both_names(shared):
    (shared / "notes.md").symlink_to("docs.md")
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            await two.give("notes.md")
            assert len(await two.edit("notes.md")) == 1 and len(await two.edit("docs.md")) == 1
            assert two.text("docs.md") == "old\n"
            two.gate.go.set()
    asyncio.run(_run())


def test_a_change_of_only_the_line_endings_asks_too(shared):
    two = Editor(shared)
    (shared / "docs.md").write_bytes(b"old\r\n")

    def rewrite(*_):
        read_file("docs.md")
        try:
            two.said = str(write_file("docs.md", "old\n"))
        except ValueError as exc:
            two.said = str(exc)
        return two.said
    two.chat.deployment.push = lambda _node, _text, _session=None, _on_event=None, event=None: setattr(
        event, "response", rewrite()) or event

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            await two.give("docs.md")
            assert len(await two.edit("docs.md")) == 1
            assert (shared / "docs.md").read_bytes() == b"old\r\n"
            two.gate.go.set()
    asyncio.run(_run())


def test_files_allow_nothing_that_was_asked_before(shared, tmp_path, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "a.txt").write_text("old\n")
    (shared / "link").symlink_to(outside)
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.chat):
            assert len(await two.edit("link/a.txt", files=["link/**"])) == 1
            assert (outside / "a.txt").read_text() == "old\n"
    asyncio.run(_run())


# ----------------------------
# When a file is free again
# ----------------------------

def test_an_idle_owners_files_are_free(shared):
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            await two.give("core/x.py")
            assert entry_of(OTHER)["tasks"][0]["files"] == ["core/x.py"]
            two.gate.go.set()
            assert await wait_for(lambda: "files" not in entry_of(OTHER)["tasks"][0])
            assert await two.edit("core/x.py") == [] and two.text("core/x.py") == "new\n"
    asyncio.run(_run())


def test_a_merge_or_a_message_that_waits_keeps_the_files(shared, monkeypatch):
    two = Editor(shared)
    two.gate.go.set()

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            await two.give("core/x.py")
            assert await wait_for(idle(two.owner))
            monkeypatch.setattr(merge_queue, "going", lambda: [SimpleNamespace(branch="modulus/coding-1")])
            assert await wait_for(lambda: "files" in entry_of(OTHER)["tasks"][0])
            monkeypatch.setattr(merge_queue, "going", list)
            assert await wait_for(lambda: "files" not in entry_of(OTHER)["tasks"][0])
            task = two.owner.tasks.tasks[1]
            with two.owner._input_lock:
                task.queued.append("go on")
                assert two.owner._session_bus_tasks()[0]["files"] == ["core/x.py"]
                # Off the queue, and not begun yet
                task.taken = task.queued.popleft()
                assert two.owner._session_bus_tasks()[0]["files"] == ["core/x.py"]
                task.taken = None
    asyncio.run(_run())


@pytest.mark.parametrize("crashed", [False, True])
def test_an_owner_that_closed_or_crashed_owns_nothing(shared, crashed):
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.chat):
            async with running(two.owner):
                await two.give("core/x.py")
                entry = entry_of(OTHER)
                two.gate.go.set()
            if crashed:
                gone = subprocess.Popen([sys.executable, "-c", ""])
                gone.wait()
                (bus.live_dir() / f"{OTHER}.json").write_text(json.dumps({**entry, "pid": gone.pid}))
            assert await two.edit("core/x.py") == [] and two.text("core/x.py") == "new\n"
    asyncio.run(_run())


def test_an_owner_is_the_same_one_after_new(shared):
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            two.gate.go.set()
            await two.give("core/x.py")
            assert await wait_for(idle(two.owner))
            before = two.owner.conversation
            two.gate.go.clear()
            two.gate.started.clear()
            await two.give("core/y.py", fresh=True)
            assert two.owner.conversation != before
            # The old brief's file is free, and the new one's belongs to the same address
            assert await two.edit("core/x.py") == []
            [question] = await two.edit("core/y.py", answer="2")
            assert OTHER in question and two.text("core/y.py") == "new\n"
            two.reset("core/y.py")
            assert await two.edit("core/y.py") == [] and two.text("core/y.py") == "new\n"
            two.gate.go.set()
    asyncio.run(_run())


def test_a_worker_of_another_coordinator_or_in_another_repository_isnt_the_owner(shared, tmp_path, monkeypatch):
    clone = tmp_path / "clone"
    git(shared, "clone", "-q", str(shared), str(clone))
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            await two.give("core/x.py")
            real = bus.list_live_sessions
            for changed in ({"reports_to": "someone"}, {"folder": str(clone)}):
                monkeypatch.setattr(bus, "list_live_sessions", lambda home=None, changed=changed: [
                    {**e, **changed} if e["session_id"] == OTHER else e for e in real(home)])
                two.reset("core/x.py")
                assert await two.edit("core/x.py") == [] and two.text("core/x.py") == "new\n"
            two.gate.go.set()
    asyncio.run(_run())


# ----------------------------
# What the coordinator is told
# ----------------------------

def test_the_reply_names_files_another_worker_has_too(shared):
    two = Editor(shared)

    async def _run():
        async with running(two.boss), running(two.owner), running(two.chat):
            assert "too, and neither" not in await two.give("core/*.py", "docs/new.md")
            for files, named in ((["core"], "core/*.py, core/x.py, core/y.py"), (["docs/*"], "docs/new.md"), (["docs.md"], "")):
                said = await session_tool("send_to_session", WORKER, "edit docs.md", files=files)
                assert (f"worker {OTHER}'s too" in said) is bool(named) and named in said, said
            two.gate.go.set()
    asyncio.run(_run())


def test_files_changed_outside_the_brief_are_told_with_their_owner(briefed_worker, monkeypatch):
    """Through the whole flow in a worktree. What writes past the file tools is what a shell command does."""
    posted: list[Any] = []
    real = reports.post
    monkeypatch.setattr(reports, "post", lambda report, home=None: (posted.append(report), real(report, home))[1])
    gate = Gate()
    other = worker_chat(gate, session=OTHER)

    async def _run():
        async with running(briefed_worker.boss), running(briefed_worker.chat), running(other):
            await session_tool("send_to_session", OTHER, "own it", files=["pkg/more.py"])
            assert await wait_for(gate.started.is_set)

            def changes():
                write_in_worktree({"pkg/calc.py": SWAPPED, "pkg/more.py": "x = 1\n", "pkg/also.py": "y = 1\n"})
                return "Done"
            briefed_worker.replies(changes)
            told = await briefed_worker.ask("@task swap them", files=["pkg/calc.py"])
            assert f"Changed outside its own files: pkg/more.py (worker {OTHER}'s), pkg/also.py." in told
            first = next(one for one in posted if one.kind == protocol.OUTCOME and one.worker == WORKER)
            assert first.data["brief"]["outside"] == [{"path": "pkg/more.py", "owner": OTHER}, {"path": "pkg/also.py"}]

            # The next request, in a worktree too, asks before the file tools change it, and tells nothing of the last one
            briefed_worker.replies(tool_call("write_file", path="pkg/more.py", content="x = 2\n"), "It said no")
            async with briefed_worker.answering("no"):
                await session_tool("send_to_session", WORKER, "@task change it")
                # The merge of the first one is told on its own, at any moment
                assert await wait_for(lambda: any('finished (done): "@task change it"' in one for one in briefed_worker.got))
            [told] = [one for one in briefed_worker.got if 'finished (done): "@task change it"' in one]
            assert "1 question asked" in told and "Changed outside" not in told
            assert any(f"pkg/more.py belongs to worker {OTHER}" in one.text for one in posted)
            assert "x = 2" not in (content_on_origin(briefed_worker.repo, "pkg/more.py") or "")
            gate.go.set()
    asyncio.run(_run())


def test_an_outcome_lists_so_many_files_and_says_how_many_there_were():
    work = Work(Brief(files=("a.py",)), outside=[{"path": f"f{n}.py"} for n in range(MAX_OUTSIDE + 5)])
    told = work.outcome()
    assert len(told["outside"]) == MAX_OUTSIDE and told["outside_count"] == MAX_OUTSIDE + 5


@pytest.mark.parametrize("name, path, matches", [
    ("core/x.py", "core/x.py", True), ("core/x.py", "Core/X.py", True), ("core/x.py", "core/x.pyi", False),
    ("core", "core/deep/x.py", True), ("core", "score/x.py", False), ("core/*", "core/deep/x.py", False),
    ("core/**", "core/deep/x.py", True), ("*.py", "x.py", True), ("*.py", "core/x.py", False), ("x.py", "core/x.py", False),
    ("**/*.py", "core/x.py", True), ("**/*.py", "x.py", True), ("core/{x,y}.py", "core/y.py", True),
    ("app/[id]/page.tsx", "app/[id]/page.tsx", True),
])
def test_which_paths_a_brief_names(quick_briefs, tmp_path, name, path, matches):
    assert matcher([name], tmp_path)(path) is matches
