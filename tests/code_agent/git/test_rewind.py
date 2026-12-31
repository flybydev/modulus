# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""/rewind and the code snapshots behind it."""
import contextlib
import io
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from code_tools.git import rewind
from rich.console import Console

from modulus.core.parser import TomlParser
from modulus.core.resources.agent import Agent
from modulus.core.resources.flow import Flow
from modulus.core.resources.human import asking
from modulus.core.serving.deployment import Deployment
from modulus.terminal.chat import TerminalChat
from tests.support.deployments import parse_deployment
from tests.support.fakes import ScriptedLLM
from tests.support.git_repos import git
from tests.support.tool_parts import code


def _chat(tmp_path, monkeypatch, hook="functions/undo.put_back"):
    from modulus.core.resources.memory import LocalConversationMemory

    (tmp_path / "functions").mkdir()
    (tmp_path / "functions/undo.py").write_text("def put_back(since):\n    return f'put back since {since > 0}'\n")
    monkeypatch.chdir(tmp_path)
    memory = LocalConversationMemory("chat")
    team = {"explainer": Agent("explainer", ScriptedLLM("a", "b", "c", "d", "e"), memories=[memory])}
    parser = TomlParser()
    flows = {"ask": Flow(parser.parse_flow_text("ask", '[node.explainer]\nagent = "explainer"'), team)}
    config = parse_deployment("demo", f'[terminal.main]\ninput = "ask"\nundo = "{hook}"\n[flow.ask]\ninput = "main"')

    class Source:
        deployment = Deployment(config, flows, memories={"explainer": {"chat": memory}})

    out = io.StringIO()
    chat = TerminalChat(Source(), "main", console=Console(file=out, width=100, color_system=None))
    return chat, memory, out


def _users(chat, memory):
    return [t.user for t in memory.history(chat.session_id, "explainer")]


def test_rewind_and_undo_put_back_the_code_the_conversation_or_both(tmp_path, monkeypatch):
    chat, memory, out = _chat(tmp_path, monkeypatch)
    texts = ["one", "two", "three", "four", "five"]
    for text in texts:
        chat.send(text)
    task = chat._active_task(None)

    def says(change, *args):
        """What the chat says as it does this; the conversation and the list of requests go together."""
        before = len(out.getvalue())
        change(*args)
        assert [r["text"] for r in task.requests] == _users(chat, memory)
        return out.getvalue()[before:]
    assert "put back since True" in says(chat.rewind, task, 4, "code") and _users(chat, memory) == texts
    # Remembered in the list, so it isn't done twice
    assert task.requests[4]["code_rewound"] is True
    assert "already put back" in says(chat.rewind, task, 4, "both") and _users(chat, memory) == texts[:4]
    assert "put back" not in says(chat.rewind, task, 3, "conversation") and _users(chat, memory) == texts[:3]
    said = says(chat.rewind, task, 1, "both")
    assert "put back since" in said and "Forgot 2 requests" in said and _users(chat, memory) == ["one"]
    said = says(chat.handle, "/undo")
    assert "put back since True" in said and "Forgot the last request (1 saved turn)" in said and _users(chat, memory) == []
    assert "Nothing to undo yet" in says(chat.handle, "/undo")


def _request(repo, text="fix it"):
    started = time.time()
    code("baseline")(text, SimpleNamespace(outputs={"route": '{"route": "task"}'}))
    return started


def test_each_request_is_restored_separately(repo):
    first = _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a - b", "a + b")
    second = _request(repo)
    code("write_file")("pkg/new.py", "x = 1\n")
    # Rewinding only the second request leaves the first one's edit
    assert "Deleted 1 new file" in code("undo")(second)
    assert "a + b" in (repo / "pkg/calc.py").read_text()
    assert "Put back 1 file" in code("undo")(first)
    assert "a - b" in (repo / "pkg/calc.py").read_text()


def test_a_file_changed_outside_modulus_asks_before_it_is_overwritten(repo):
    started = _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a - b", "a + b")
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return 42\n")
    asked = []

    def person(question, choices):
        asked.append(question)
        return "skip"
    with asking(person):
        said = code("undo")(started)
    assert asked and "pkg/calc.py" in asked[0]
    assert "Left 1 file(s) alone" in said and "return 42" in (repo / "pkg/calc.py").read_text()

    started = _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "return 42", "return 43")
    (repo / "pkg/calc.py").write_text("def add(a, b):\n    return 44\n")
    with asking(lambda question, choices: "overwrite"):
        assert "Put back 1 file" in code("undo")(started)
    assert "return 42" in (repo / "pkg/calc.py").read_text()


def test_only_the_last_requests_are_kept(repo, monkeypatch):
    monkeypatch.setattr(rewind, "KEEP_REQUESTS", 3)
    base = time.time()
    for i in range(rewind.KEEP_REQUESTS + 5):
        rewind.begin_request(base + i)
    kept = rewind._folders()
    assert len(kept) == rewind.KEEP_REQUESTS
    assert rewind._manifest(kept[0])["at"] == base + 5


class _Task:
    """One code-flow request in its own temporary worktree, which can be entered, left and re-entered so
    two requests can be in flight at once, as two chat tasks are."""

    def __init__(self, repo, tmp_path, name, session, task):
        self.repo, self.name, self.session, self.task = repo, name, session, task
        self.wt = tmp_path / name
        self.branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        git(repo, "worktree", "add", "-b", f"flow-{name}", str(self.wt))
        self.started = 0.0

    @contextlib.contextmanager
    def active(self):
        from modulus.core.resources.agent import ORIGIN_BRANCH, ORIGIN_WORKSPACE, WORKSPACE_OVERRIDE
        from modulus.core.sessions.bus import with_session_context

        tokens = [(ORIGIN_WORKSPACE, ORIGIN_WORKSPACE.set(str(self.repo))), (ORIGIN_BRANCH, ORIGIN_BRANCH.set(self.branch)),
                  (WORKSPACE_OVERRIDE, WORKSPACE_OVERRIDE.set(str(self.wt)))]
        try:
            with with_session_context(self.session, self.task, str(self.repo)):
                yield
        finally:
            for var, token in reversed(tokens):
                var.reset(token)

    def begin(self):
        with self.active():
            self.started = time.time()
            _request(self.repo)

    def edit(self, path, old, new):
        with self.active():
            code("read_file")(path)
            code("edit_file")(path, old, new)

    def merge(self):
        with self.active():
            git(self.wt, "add", "-A")
            git(self.wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", self.name)
            assert "erged" in code("merge_to_origin")()
        git(self.repo, "worktree", "remove", "--force", str(self.wt))


def _worktree_request(repo, tmp_path, name, session, task, edits):
    """A whole request in a worktree: edit there, commit, merge to the origin, drop the worktree."""
    one = _Task(repo, tmp_path, name, session, task)
    one.begin()
    for path, old, new in edits:
        one.edit(path, old, new)
    one.merge()
    return one.started


def _two_file_repo(repo):
    (repo / "pkg/other.py").write_text("v = 1\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "other")


def test_chat_undo_and_rewind_use_the_deployments_real_hook(repo, tmp_path, monkeypatch):
    from modulus.cli.commands.init import HOME_TEMPLATE
    path = repo / "pkg/calc.py"
    chat, memory, out = _chat(tmp_path, monkeypatch, hook=f"{HOME_TEMPLATE}/functions/code.undo")
    chat.send("one")
    task = chat._active_task(None)
    _worktree_request(repo, tmp_path, "w1", chat.session_id, task.id, [("pkg/calc.py", "a - b", "a + b")])
    task.requests[-1]["started"] = 0.0
    assert "a + b" in path.read_text()
    history = git(repo, "log", "--oneline")
    chat.undo(task=task)
    assert "a - b" in path.read_text()
    assert "merged as a commit" in out.getvalue() and "Put back 1 file" in out.getvalue()
    assert git(repo, "log", "--oneline") == history  # history is never rewritten
    # The person commits the put-back files, then /rewind goes through the same hook
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-am", "undo")
    _worktree_request(repo, tmp_path, "w2", chat.session_id, task.id, [("pkg/calc.py", "a - b", "a * b")])
    chat.send("two")
    task.requests[-1]["started"] = 0.0
    chat.rewind(task, len(task.requests) - 1, "code")
    assert "a - b" in path.read_text()


def test_two_tasks_in_flight_rewinding_one_leaves_the_other(repo, tmp_path):

    from modulus.core.sessions.bus import with_session_context
    _two_file_repo(repo)
    one = _Task(repo, tmp_path, "t1", "s1", 1)
    two = _Task(repo, tmp_path, "t2", "s1", 2)
    one.begin()
    two.begin()
    one.edit("pkg/calc.py", "a - b", "a + b")
    two.edit("pkg/other.py", "v = 1", "v = 2")
    one.merge()
    two.merge()
    # Task 1 rewinds to before both requests started
    with with_session_context("s1", 1, str(repo)):
        rewind.restore(one.started)
    assert "a - b" in (repo / "pkg/calc.py").read_text()
    assert "v = 2" in (repo / "pkg/other.py").read_text()
    with with_session_context("s1", 2, str(repo)):
        assert "Put back 1 file" in rewind.restore(0)
    assert "v = 1" in (repo / "pkg/other.py").read_text()


def test_undo_in_one_workspace_leaves_another_tasks_changes(repo):
    from modulus.core.sessions.bus import with_session_context
    with with_session_context("s1", 1, str(repo)):
        started = time.time()
        _request(repo)
    with with_session_context("s1", 2, str(repo)):
        _request(repo)
        code("write_file")("pkg/two.py", "t = 2\n")
    with with_session_context("s1", 1, str(repo)):
        code("write_file")("pkg/one.py", "t = 1\n")
        code("undo")(started, "s1")
    assert not (repo / "pkg/one.py").exists()
    assert (repo / "pkg/two.py").exists()


def test_old_snapshots_across_sessions_stay_capped(repo, monkeypatch):

    from modulus.core.sessions.bus import with_session_context
    monkeypatch.setattr(rewind, "MAX_TOTAL_BYTES", 1)
    legacy = repo / ".modulus/rewind/00000000000000001.000000"
    legacy.mkdir(parents=True)
    (legacy / "manifest.json").write_text("{}")
    newest = []
    for n in range(6):
        with with_session_context(f"s{n % 2}", 1, str(repo)):
            rewind.begin_request(time.time() + n)
            code("write_file")("pkg/a.py", "y" * 60)
            newest = [*newest[-1:], rewind._current[rewind._store()]]
    with with_session_context("s1", 1, str(repo)):
        rewind.checkpoint("tried")
        tried = rewind._current[rewind._store()]

    def left():
        rewind.prune()
        return {p for p in (repo / ".modulus/rewind").glob("*/*/*") if p.is_dir()}

    def age(*folders):
        at = time.time() - 25 * 3600
        for path in (p for folder in folders for p in (*folder.iterdir(), folder)):
            os.utime(path, (at, at))
    # Another process prunes: s0's newest request is a day old and goes. s1's was changed since, in its checkpoint, so it
    # may still be running and stays from its first folder on, also while that checkpoint's manifest is being written
    rewind._current.clear()
    age(*newest, tried)
    for manifest in (tried / "manifest.json").read_text(), "":
        (tried / "manifest.json").write_text(manifest)
        assert left() == {newest[1], tried}
    assert not legacy.exists()
    # This process's own running request stays whole whatever its age, and another's of that age doesn't
    age(newest[1], tried)
    rewind._current[tried.parent] = tried
    assert left() == {newest[1], tried}
    rewind._current.clear()
    assert left() == {tried}, "only the newest folder of the whole store always stays"


def _gone_once_listed(monkeypatch, gone):
    """Remove the file or folder `gone` as soon as the folder it's in has been listed, as another session's cleanup may."""
    listed = Path.iterdir

    def iterdir(self):
        yield from sorted(listed(self))
        if self == gone.parent and gone.exists():
            shutil.rmtree(gone) if gone.is_dir() else gone.unlink()
    monkeypatch.setattr(Path, "iterdir", iterdir)


def test_what_another_sessions_cleanup_removes_meanwhile_is_passed_over(repo, monkeypatch):
    base = repo / ".modulus/rewind"
    # A request, a task's folder and a session's folder, each gone between being listed and being read
    for n, depth in enumerate(("1/0000000000001.000000", "1", "")):
        for read in (lambda: rewind.begin_request(5.0, "mine"), lambda: rewind.others_since(2.0)):
            for session, at in ((f"gone{n}", 1.0), ("left", 3.0)):
                folder = base / session / "1" / f"{at:020.6f}"
                folder.mkdir(parents=True, exist_ok=True)
                rewind._save(folder, {"at": at, "files": {}})
            with monkeypatch.context() as patch:
                _gone_once_listed(patch, base / f"gone{n}" / depth)
                assert read() in (None, True)
            assert not (base / f"gone{n}" / depth).exists()
            assert (base / "left/1/0000000000003.000000/manifest.json").exists()

    # The running request's own folder isn't passed over
    rewind.begin_request(6.0, "mine")
    _gone_once_listed(monkeypatch, rewind._current[rewind._store()])
    with pytest.raises(FileNotFoundError):
        rewind._prune_tree()


def test_a_request_begins_while_another_session_removes_or_fills_empty_folders(repo, monkeypatch):
    mine, theirs = (repo / ".modulus/rewind" / name / "0" for name in ("mine", "theirs"))
    theirs.mkdir(parents=True)
    mkdir, rmdir = Path.mkdir, Path.rmdir
    removed = []

    def made(self, *args, **kwargs):
        mkdir(self, *args, **kwargs)
        if self == mine and not removed:
            removed.append(self)
            rmdir(self)

    def filled(self):
        if self == theirs:
            mkdir(self / "0000000000009.000000")
        rmdir(self)
    monkeypatch.setattr(Path, "mkdir", made)
    monkeypatch.setattr(Path, "rmdir", filled)
    rewind.begin_request(5.0, "mine")
    assert removed and [f.name for f in rewind._folders("mine")] == ["0000000000005.000000"]
    assert (theirs / "0000000000009.000000").is_dir()


def test_sessions_do_not_rewind_each_other(repo):
    rewind.begin_request(time.time(), "alpha")
    code("write_file")("pkg/a.py", "a = 1\n")
    rewind.begin_request(time.time(), "beta")
    code("write_file")("pkg/b.py", "b = 1\n")
    said = code("undo")(0.0, "alpha")
    assert "Deleted 1 new file" in said, said
    assert not (repo / "pkg/a.py").exists(), said
    assert (repo / "pkg/b.py").exists(), said


def test_a_dirty_file_with_a_space_keeps_its_uncommitted_edit(repo):
    (repo / "a b.txt").write_text("committed\n")
    import subprocess
    subprocess.run(["git", "add", "a b.txt"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=P", "-c", "user.email=p@x.org", "commit", "-qm", "spaced"], cwd=repo, check=True)
    (repo / "a b.txt").write_text("my uncommitted edit\n")
    started = _request(repo)
    code("run_command")("echo changed > 'a b.txt'")
    assert (repo / "a b.txt").read_text() == "changed\n"
    code("undo")(started)
    assert (repo / "a b.txt").read_text() == "my uncommitted edit\n"


def test_picker_chooses_by_position_and_mode(tmp_path, monkeypatch):
    chat, memory, out = _chat(tmp_path, monkeypatch)
    for text in ("same", "same", "same"):
        chat.send(text)
    task = chat._active_task(None)
    answers = iter([1, "conversation only"])

    def choose(choices, read_key=None, write=None, allow_other=True):
        answer = next(answers)
        return choices[answer] if isinstance(answer, int) else answer
    chat._choose = choose
    chat.rewind_picker(task)
    # Newest first: index 1 is the middle request, so one earlier request stays
    assert len(task.requests) == 1 and len(_users(chat, memory)) == 1
    assert "put back" not in out.getvalue()


def test_the_agent_can_undo_its_own_changes_back_to_a_checkpoint(repo):
    request = _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a - b", "a + b")
    assert "Checkpoint 'fixed'" in code("checkpoint")("fixed")
    code("edit_file")("pkg/calc.py", "a + b", "a * b")
    code("write_file")("pkg/try.py", "x = 1\n")
    # Back to the checkpoint: the attempt after it is gone, the fix before it stays
    undone = code("undo_to_checkpoint")("fixed")
    assert "Put back 1 file" in undone and "Deleted 1 new file" in undone
    assert "a + b" in (repo / "pkg/calc.py").read_text() and not (repo / "pkg/try.py").exists()
    # It keeps recording: a later change can be undone too, and the person's /undo still covers the request
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a + b", "a - b + 0")
    assert "Put back 1 file" in code("undo_to_checkpoint")("fixed")
    assert "a + b" in (repo / "pkg/calc.py").read_text()
    assert "Put back 1 file" in code("undo")(request)
    assert "a - b" in (repo / "pkg/calc.py").read_text()

    # Without a name it's back to the start of the request
    _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a - b", "a + b")
    assert "no checkpoint named 'nope'" in code("undo_to_checkpoint")("nope")
    assert "Put back 1 file" in code("undo_to_checkpoint")()
    assert "a - b" in (repo / "pkg/calc.py").read_text()
    assert "No files changed" in code("undo_to_checkpoint")()


def test_the_last_requests_changes_can_be_shown_as_a_diff(repo):
    started = _request(repo)
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a - b", "a + b")
    code("write_file")("pkg/new.py", "x = 1\n")
    shown = code("changes")(started)
    assert "--- a/pkg/calc.py" in shown and "-    return a - b" in shown and "+    return a + b" in shown
    assert "+++ b/pkg/new.py" in shown and "+x = 1" in shown
    # Showing changes nothing: /undo still puts it all back
    assert "Put back 1 file" in code("undo")(started)
    assert "No files changed" in code("changes")(_request(repo))


def test_undo_puts_back_the_files_the_last_task_changed(repo):
    import time
    from types import SimpleNamespace

    (repo / "notes.txt").write_text("mine, not committed\n")
    started = time.time()
    code("baseline")("fix it", SimpleNamespace(outputs={"route": '{"route": "task"}'}))
    # Only files changed through the tools are recorded, so the changes go through them
    code("read_file")("pkg/calc.py")
    code("edit_file")("pkg/calc.py", "a - b", "a + b")
    code("write_file")("pkg/new.py", "x = 1\n")
    with asking(lambda question, choices: choices[0]):
        code("run_command")("rm tests/test_calc.py")
    said = code("undo")(started)
    assert "Put back 2 file(s)" in said and "pkg/new.py" in said
    assert "a - b" in (repo / "pkg/calc.py").read_text() and (repo / "tests/test_calc.py").is_file()
    assert not (repo / "pkg/new.py").exists()
    # What the person had before the request is left alone
    assert (repo / "notes.txt").read_text() == "mine, not committed\n"
    # A question since then: nothing to put back
    assert "didn't change files" in code("undo")(time.time())


def test_revert_takes_back_chosen_hunks_in_the_checkout(repo):
    """/review's revert: chosen hunks of what a request changed go back, and a created file left empty is deleted."""
    import difflib

    from modulus.core.git import hunks

    before = "".join(f"x{i} = {i}\n" for i in range(30))
    (repo / "pkg/many.py").write_text(before)
    after = before.replace("x1 = 1\n", "x1 = 100\n").replace("x28 = 28\n", "x28 = 2800\n")
    (repo / "pkg/many.py").write_text(after)
    (repo / "pkg/new.py").write_text("made = True\n")
    patch = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), "a/pkg/many.py",
                                         "b/pkg/many.py"))
    patch += "".join(difflib.unified_diff([], ["made = True\n"], "/dev/null", "b/pkg/new.py"))
    files = hunks.parse(patch)
    files[0].hunks = files[0].hunks[1:]          # keep the first change, take back the second
    said = code("revert")(hunks.patch(files))
    assert "Took back hunks in 2 file(s)" in said
    assert (repo / "pkg/many.py").read_text() == before.replace("x1 = 1\n", "x1 = 100\n")
    assert not (repo / "pkg/new.py").exists()
    # Nothing left to match: it says so instead of writing
    assert "changed since" in code("revert")(hunks.patch(files[:1]))
