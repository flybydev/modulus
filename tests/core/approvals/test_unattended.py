# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for approvals in automatic turns, with nobody watching: what is left for the person, and how it's answered."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from code_tools import session_tools
from code_tools.approvals import classifier, decision_log, paths, permissions, saved_rules
from textual import events

from modulus.core.resources.agent import Agent, Request, answering
from modulus.core.resources.human import ask_user, asking, can_ask, is_unattended, unattended
from modulus.core.resources.inbox import with_inbox
from modulus.core.resources.llm.messages import LLMResponse
from modulus.terminal.screen import bottom_dock
from modulus.terminal.screen.textual_app import ModulusTerminalApp
from tests.support.approvals import decisions, scripted_classifier, tool_results
from tests.support.fakes import ScriptedLLM, tool_call
from tests.support.sessions import make_chat
from tests.support.tool_parts import shell
from tests.support.waiting import wait_for

# The real one: tests find none (no_cheap_model in conftest.py)
get_classifier_llm = classifier.get_classifier_llm


def test_auto_turn_run_command_waits_for_the_person_without_blocking(tmp_path, monkeypatch):
    """An automatic turn's run_command approval is left for the person without blocking, and shown in /watchers."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.delenv("UNATTENDED_APPROVAL_POLICY", raising=False)

    approval_results: list[str | None] = []
    done = threading.Event()

    def reply(text, *args, **kwargs):
        res = shell._approve("git push origin main")
        approval_results.append(res)
        done.set()
        return "done"

    chat = make_chat(reply)

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.run_request(chat.tasks.current, "[automatic] wake-up: check branch")
            assert await wait_for(done.is_set), "automatic turn blocked instead of refusing"
            assert approval_results and approval_results[0] is not None
            assert "not done" in approval_results[0] and "waiting" in approval_results[0]
            assert not chat.tasks.current.auto_refusals
            assert len(chat.tasks.current.inbox.kept_questions()) == 1

            transcript_text = "\n".join(str(x) for x in chat.tasks.current.transcript)
            assert "waiting for your answer:" in transcript_text

            # /watchers lists the question, with the request it came from
            chat.handle("/watchers")
            listed = "\n".join(str(x) for x in chat.tasks.current.transcript)[len(transcript_text):]
            assert "git push origin main" in listed and "wake-up: check branch" in listed

    asyncio.run(_run())


def test_classifier_policy_approves_pytest_and_refuses_push_and_dangerous(tmp_path, monkeypatch):
    """Classifier policy approves pytest -q, refuses git push, and always refuses dangerous commands."""
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", "classifier")

    seen_commands: list[str] = []
    seen_systems: list[str | None] = []
    seen_timeouts: list[float | None] = []

    class FakeClassifierLLM:
        def chat(self, messages, system=None, tools=None, timeout=None):
            # Real LLM adapters only accept user/assistant/tool roles and take the prompt via system=
            assert all(m.role == "user" for m in messages), f"unexpected roles: {[m.role for m in messages]}"
            assert system and "unattended" in system.lower(), f"missing classifier system prompt: {system!r}"
            assert timeout is not None and timeout > 0
            seen_systems.append(system)
            seen_timeouts.append(timeout)
            user_msg = messages[-1].content or ""
            seen_commands.append(user_msg)
            if "pytest -q" in user_msg:
                return LLMResponse(text=json.dumps({"decision": "allow", "reason": "local test run"}))
            return LLMResponse(text=json.dumps({"decision": "ask", "reason": "pushes to remote"}))

    monkeypatch.setattr(classifier, "get_classifier_llm", lambda: FakeClassifierLLM())

    reported: list[str] = []
    with unattended(reported.append):
        # 1. pytest -q -> approved
        res_pytest = shell._approve("pytest -q")
        assert res_pytest is None
        assert len(seen_systems) == 1
        assert any("classifier approved" in r and "pytest -q" in r and "local test run" in r for r in reported)

        # 2. git push -> refused by classifier
        res_push = shell._approve("git push origin main")
        assert res_push is not None
        assert len(seen_systems) == 2
        assert "pushes to remote" in res_push
        assert any("classifier refused" in r and "git push origin main" in r and "pushes to remote" in r for r in reported)

        # 3. dangerous command -> always refused without calling classifier
        calls_before = len(seen_commands)
        res_danger = shell._approve("rm -rf /")
        assert res_danger is not None
        assert "dangerous" in res_danger
        assert len(seen_commands) == calls_before
        assert any("automatic turn refused" in r and "rm -rf /" in r and "dangerous" in r for r in reported)


def test_person_driven_turn_still_asks(tmp_path, monkeypatch):
    """Person-driven turns are unchanged: not unattended, can_ask() is True, and ask_user asks."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    observed: dict[str, object] = {}
    done = threading.Event()

    def reply(text, *args, **kwargs):
        observed["is_unattended"] = is_unattended()
        observed["can_ask"] = can_ask()
        observed["answer"] = ask_user("Run migration?", ["yes", "no"])
        done.set()
        return "ok"

    chat = make_chat(reply)
    chat._make_task_asker = lambda task: (lambda q, choices=None: "yes")  # type: ignore[method-assign]

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.run_request(chat.tasks.current, "please run the migration")
            assert await wait_for(done.is_set)
            assert observed["is_unattended"] is False
            assert observed["can_ask"] is True
            assert observed["answer"] == "yes"

    asyncio.run(_run())


def test_classifier_policy_from_modulus_toml_vars_and_real_llm_builder(tmp_path, monkeypatch):
    """Policy is read from modulus.toml [vars] when env is unset, and _get_classifier_llm uses build_providers/build_llms."""
    from typer.testing import CliRunner

    from modulus.cli.main import app as cli_app
    from modulus.core.resources.llm.llm import LLM

    home = tmp_path / "home"
    monkeypatch.setenv("MODULUS_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    res = CliRunner().invoke(cli_app, ["update", "--home-only", "--ollama", "http://127.0.0.1:11434"])
    assert res.exit_code == 0, res.output

    toml_path = home / "modulus.toml"
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace(
            '# UNATTENDED_APPROVAL_POLICY = "classifier"',
            'UNATTENDED_APPROVAL_POLICY = "classifier"',
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("UNATTENDED_APPROVAL_POLICY", raising=False)
    monkeypatch.chdir(home)
    monkeypatch.setattr(classifier, "_CLASSIFIER_CACHE", None)

    # In ask mode only the file's own setting can say so
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    assert saved_rules.unattended_approval_policy() == "classifier"
    llm = get_classifier_llm()
    assert isinstance(llm, LLM)
    # Second call returns the cached instance without re-loading the project
    assert get_classifier_llm() is llm

    # Builder errors are never an allow
    monkeypatch.setattr(classifier, "get_classifier_llm", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    verdict = classifier.classify(shell.command_action("pytest -q"))
    assert verdict.answer == "none"
    assert "boom" in verdict.reason


def test_background_helper_from_person_turn_leaves_its_question(tmp_path, monkeypatch):
    """A background helper spawned from a person-driven turn leaves its question in the task it works for."""
    import contextvars

    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    helper_done = threading.Event()
    helper_result: dict[str, object] = {}

    def reply(text, *args, **kwargs):
        ctx = contextvars.copy_context()

        def bg():
            with unattended():
                helper_result["denied"] = shell._approve("git push origin main")
            helper_done.set()

        t = threading.Thread(target=ctx.run, args=(bg,), daemon=True)
        t.start()
        t.join(timeout=5)
        return "ok"

    chat = make_chat(reply)

    async def _run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            chat.run_request(chat.tasks.current, "spawn a helper")
            assert helper_done.wait(timeout=5)
            assert "not done" in str(helper_result["denied"])
            assert ["git push origin main" in q.question for q in chat.tasks.current.inbox.kept_questions()] == [True]

    asyncio.run(_run())


def test_piped_input_enforces_unattended(tmp_path, monkeypatch):
    """Legacy non-Textual run_request path enters unattended mode on [automatic] turns and reports refusals."""
    monkeypatch.setenv("MODULUS_DISABLE_SESSION_BUS", "1")
    monkeypatch.setenv("MODULUS_CWD", str(tmp_path))

    observed: dict[str, object] = {}

    def reply(text, *args, **kwargs):
        observed["is_unattended"] = is_unattended()
        observed["denied"] = shell._approve("git push origin main")
        return "ok"

    chat = make_chat(reply)
    assert chat._textual_app is None
    chat.run_request(chat.tasks.current, "[automatic] build finished")
    assert observed["is_unattended"] is True
    assert observed["denied"] is not None
    assert any("git push origin main" in r for r in chat.tasks.current.auto_refusals)


# --- Questions kept until the person is back ---

def _answer(inbox, answer):
    return inbox.box.answer_question(inbox.box.kept_questions()[0].id, answer)


async def _until(condition):
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("it didn't happen in time")


@pytest.mark.parametrize("key", ["1", "4"])
def test_an_automatic_turn_leaves_its_question_does_other_work_and_hears_the_answer(repo, code_chat, key):
    allowed = key == "1"
    made = code_chat(tool_call("run_command", command="touch made.txt"),
                     tool_call("run_command", command="touch made.txt"),
                     tool_call("read_file", path="pkg/calc.py"),
                     tool_call("edit_file", path="pkg/calc.py", old="a - b", new="a + b"),
                     "Fixed add. Making made.txt waits for you.",
                     *([tool_call("run_command", command="touch made.txt")] if allowed else []), "All done.")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: made.answers and not app._focused_task_busy())
            assert made.answers == ["Fixed add. Making made.txt waits for you."]
            assert "a + b" in (repo / "pkg/calc.py").read_text() and not (repo / "made.txt").exists()
            first, second = tool_results(made.llm)[:2]
            assert "not done" in first and "The question is waiting for them" in first and first == second
            assert len(task.inbox.kept_questions()) == 1

            await pilot.press("x")
            assert chat._draft == "" and [q["choices"] for q in task.questions] == [
                ["yes", "yes, for this session: `touch` with any arguments",
                 "yes, always in this workspace: `touch` with any arguments", "no",
                 "yes, always in every project: `touch` with any arguments"]]
            await pilot.press(key)
            await _until(lambda: len(made.answers) == 2)
            told = made.requests[1]
            assert told.startswith("[automatic] The person answered") and "touch made.txt" in told
            assert ("allowed this" in told) is allowed and ("declined" in told) is not allowed
            assert (repo / "made.txt").exists() is allowed
            assert not task.inbox.kept_questions() and not task.questions
    asyncio.run(run())
    assert [(e["person"], e["outcome"]) for e in decisions()] == [
        (None, "pending"), ("yes", "allowed") if allowed else ("no", "declined")]


def test_questions_come_in_order_and_esc_leaves_one_for_later(code_chat):
    made = code_chat(tool_call("run_command", command="touch a.txt"), tool_call("run_command", command="mkdir b.d"),
                     "Both wait.", "ok", "ok")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: made.answers and not app._focused_task_busy())
            await pilot.press("x")
            [batch] = task.questions
            assert "1. $ touch a.txt" in batch["question"] and "2. $ mkdir b.d" in batch["question"]
            await pilot.press("3")       # choose one by one
            shown = [q["question"] for q in task.questions]
            assert len(shown) == 2 and "touch a.txt" in shown[0] and "mkdir b.d" in shown[1]
            await pilot.press("escape")
            await pilot.press("4")
            await _until(lambda: len(made.answers) == 2 and not app._focused_task_busy())
            assert "mkdir b.d" in made.requests[1]
            # Put off: a key types again, and only the command brings it back
            await pilot.press("x", "backspace")
            assert not task.questions and len(task.inbox.kept_questions()) == 1
            chat.handle("/watchers ask")
            assert ["touch a.txt" in q["question"] for q in task.questions] == [True]
    asyncio.run(run())


@pytest.mark.parametrize("key, allowed", [("1", True), ("4", False)])
def test_questions_left_by_an_automatic_turn_are_answered_at_once(code_chat, key, allowed):
    made = code_chat(tool_call("run_command", command="touch a.txt"), tool_call("run_command", command="mkdir b.d"),
                     "Both wait.", "ok", "ok")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: made.answers and not app._focused_task_busy())
            await pilot.press("x")
            assert len(task.questions) == 1 and not task.held_by_question()
            await pilot.press("escape")          # leaves both for later
            assert not task.questions and len(task.inbox.kept_questions()) == 2
            chat.handle("/watchers ask")
            assert len(task.questions) == 1
            await pilot.press(key)
            await _until(lambda: len(made.answers) >= 2 and not app._focused_task_busy() and not task.queued)
            assert not task.inbox.kept_questions() and not task.questions
    asyncio.run(run())
    # Each answer is a message of its own; the second may join the turn the first one started
    told = [part for message in made.llm.messages[-1] if message.role == "user"
            for part in str(message.content).split("[automatic] ") if part.startswith("The person answered")]
    told = told if len(told) == 2 else [text.removeprefix("[automatic] ") for text in made.requests[1:]]
    for message, command in zip(told, ("touch a.txt", "mkdir b.d"), strict=True):
        assert message.startswith("The person answered") and command in message
        assert ("allowed this" in message) is allowed
    assert [(e["person"], e.get("batched", False)) for e in decisions()] == [
        (None, False)] * 2 + [("yes" if allowed else "no", True)] * 2


def test_a_key_typed_right_after_the_question_appears_doesnt_answer_it(repo, code_chat, monkeypatch):
    monkeypatch.setattr(bottom_dock, "KEPT_QUESTION_PAUSE", 3600.0)
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.")

    async def run():
        app = ModulusTerminalApp(made.chat)
        async with app.run_test(size=(100, 30)) as pilot:
            made.chat.tasks.current.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: made.answers and not app._focused_task_busy())
            await pilot.press("v", "1", "enter")
            assert len(made.chat.tasks.current.questions) == 1
    asyncio.run(run())
    assert not (repo / "a.txt").exists() and len(decisions()) == 1


def _on_screen(app) -> str:
    """The question on screen, as last drawn; "" for none."""
    return app._shown_question["question"] if app._shown_question is not None else ""


async def _idle(app):
    await _until(lambda: not app._focused_task_busy())


def test_a_kept_question_shows_by_itself_and_only_its_first_key_is_ignored(code_chat):
    made = code_chat("ok")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            told = []
            chat._get_notifier().notify_auto = lambda *args, **kwargs: told.append(args)

            def helper():
                with with_inbox(task.inbox), unattended():
                    shell._approve("touch a.txt")
            await asyncio.to_thread(helper)         # the task itself is idle all the time
            await _until(lambda: "touch a.txt" in _on_screen(app))
            assert len(told) == 1 and "press a key" not in "\n".join(map(str, task.transcript))
            await pilot.press("1")
            assert len(task.questions) == 1 and decisions()[-1]["outcome"] == "pending"
            await pilot.press("1")
            await _until(lambda: made.requests)
            assert "allowed this: touch a.txt" in made.requests[0]
    asyncio.run(run())


def test_a_kept_question_waits_for_the_turn_to_end(code_chat):
    asked, go_on = threading.Event(), threading.Event()

    def turn(text):
        shell._approve("touch a.txt")
        asked.set()
        go_on.wait(10)
        return "It waits."
    chat = make_chat(turn)

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(asked.is_set)
            app._tick()
            assert task.inbox.kept_questions() and not task.questions and not _on_screen(app)
            go_on.set()
            await _until(lambda: "touch a.txt" in _on_screen(app))
    asyncio.run(run())


def test_a_kept_question_waits_for_an_empty_prompt(code_chat):
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            await pilot.press("h", "i")
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: made.answers)
            await _idle(app)
            app._tick()
            await pilot.press("1")
            assert chat._draft == "hi1" and not task.questions and not _on_screen(app)
            await pilot.press("backspace", "backspace", "backspace")
            await _until(lambda: "touch a.txt" in _on_screen(app))
    asyncio.run(run())


def test_an_automatic_turn_runs_past_the_question_on_screen_which_comes_back(code_chat):
    started, go_on, requests = threading.Event(), threading.Event(), []

    def turn(text):
        requests.append(text)
        if len(requests) == 1:
            shell._approve("touch a.txt")
        if len(requests) == 2:
            started.set()
            go_on.wait(10)
        return f"answer {len(requests)}"
    chat = make_chat(turn)

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: _on_screen(app))
            await pilot.press("x", *"only b")
            [asked] = task.questions
            assert app._question_buf == "only b"
            task.inbox.deliver("[automatic] wake-up: again")
            await _until(started.is_set)
            await _until(lambda: not _on_screen(app))
            # Still open for a coordinator and `modulus answer`, but a key here goes to the prompt
            assert [info["id"] for info in app.pending_question_infos()] == [asked["id"]]
            assert app.pending_question_infos()[0]["kept"] is True
            await pilot.press("1", "backspace")
            go_on.set()
            await _until(lambda: _on_screen(app))
            assert list(task.questions) == [asked] and app._question_buf == "only b"
            await pilot.press("enter")               # it came back by itself: ignored
            assert list(task.questions) == [asked]
            await pilot.press(*" too", "enter")
            await _until(lambda: len(requests) == 3)
            assert "only b too" in requests[2]
    asyncio.run(run())


def test_a_kept_question_doesnt_hold_back_the_approval_a_request_waits_for(repo, code_chat):
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.",
                     tool_call("run_command", command="mkdir b.d"), "Made it.")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: "touch a.txt" in _on_screen(app))
            chat.deliver_attached_input(task.id, "make b.d")
            await _until(lambda: "mkdir b.d" in _on_screen(app))
            await _until(lambda: task.held_by_question())
            await pilot.press("1")
            await _until(lambda: "Made it." in made.answers)
            await _until(lambda: "touch a.txt" in _on_screen(app))
    asyncio.run(run())
    assert (repo / "b.d").exists() and not (repo / "a.txt").exists()


@pytest.mark.parametrize("seconds, expected", [(3600.0, True), (0.0, False)])
def test_asking_for_the_questions_counts_as_reading_them_only_for_a_moment(code_chat, monkeypatch, seconds, expected):
    """/watchers ask during a turn: a question that shows long after it comes by itself."""
    monkeypatch.setattr(bottom_dock, "EXPECTED_SECONDS", seconds)
    asked, go_on, requests = threading.Event(), threading.Event(), []

    def turn(text):
        requests.append(text)
        if len(requests) == 1:
            shell._approve("touch a.txt")
            asked.set()
            go_on.wait(10)
        return "It waits."
    chat = make_chat(turn)

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(asked.is_set)
            chat.handle("/watchers ask")
            assert len(task.questions) == 1 and not _on_screen(app)
            go_on.set()
            await _until(lambda: _on_screen(app))
            await pilot.press("1")
            assert bool(task.inbox.kept_questions()) is not expected
    asyncio.run(run())


def test_an_ignored_key_starts_the_pause_again(code_chat, monkeypatch):
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.")
    now = [1000.0]
    monkeypatch.setattr(bottom_dock, "KEPT_QUESTION_PAUSE", 0.6)

    async def run():
        app = ModulusTerminalApp(made.chat)
        async with app.run_test(size=(100, 30)):
            task = made.chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: _on_screen(app))
            [asked] = task.questions
            monkeypatch.setattr(bottom_dock, "time", SimpleNamespace(monotonic=lambda: now[0]))
            ignored = []
            # An hour later someone types without looking, each key within the pause of the last one
            for _ in range(4):
                ignored.append(app._too_early(asked))
                now[0] += 0.4
            now[0] += 0.3
            assert ignored == [True] * 4 and not app._too_early(asked)
    asyncio.run(run())


def test_a_paste_that_comes_with_the_question_is_ignored(code_chat):
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.")

    async def run():
        app = ModulusTerminalApp(made.chat)
        async with app.run_test(size=(100, 30)):
            made.chat.tasks.current.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: _on_screen(app))
            app.on_paste(events.Paste("yes"))
            assert app._question_buf == ""
            app.on_paste(events.Paste("yes"))
            assert app._question_buf == "yes"
    asyncio.run(run())


def test_a_question_put_off_stays_off_when_the_task_goes_on(code_chat):
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.", "Woken.")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: _on_screen(app))
            await pilot.press("x", "escape")
            task.inbox.deliver("[automatic] wake-up: again")
            await _until(lambda: made.answers[1:] == ["Woken."])
            await _idle(app)
            app._tick()
            assert not task.questions and not _on_screen(app) and len(task.inbox.kept_questions()) == 1
    asyncio.run(run())


def test_a_question_being_answered_elsewhere_isnt_put_again(code_chat):
    """Between leaving the screen and reaching the inbox, an answer from another thread is in neither."""
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.", "ok")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)):
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: _on_screen(app))
            [asked] = task.questions
            answered, half, go_on = asked["then"], threading.Event(), threading.Event()

            def slowly(answer):
                half.set()
                go_on.wait(10)
                answered(answer)
            asked["then"] = slowly
            other = threading.Thread(target=app.answer_question, args=(asked["id"], "no"))
            other.start()
            await _until(half.is_set)
            app._tick()
            assert not task.questions and task.inbox.kept_questions()
            go_on.set()
            await asyncio.to_thread(other.join, 10)
            assert not task.questions and not task.inbox.kept_questions()
            await _until(lambda: len(made.answers) == 2)
    asyncio.run(run())


def test_a_shown_question_doesnt_hold_up_wake_ups_and_new_drops_it(code_chat):
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.", "Woken.")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: made.answers and not app._focused_task_busy())
            await pilot.press("x")
            assert task.questions
            task.inbox.deliver("[automatic] wake-up: again")
            await _until(lambda: made.answers[1:] == ["Woken."])
            assert task.questions
            chat.handle("/new", task=task)
            assert not task.questions and not task.inbox.kept_questions()
    asyncio.run(run())


def test_switching_to_a_task_shows_its_question_and_leaving_the_chat_answers_nothing(repo, code_chat):
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            other = chat.tasks.new("monitor")
            chat._ensure_task_inbox(other).deliver("[automatic] wake-up: go on")
            await _until(lambda: made.answers and other.id not in app._busy_tasks and other.inbox.kept_questions())
            await pilot.press("x", "backspace")
            assert not chat.tasks.tasks[1].questions and not other.questions     # it's the other task's
            app.focus_task(other.id)
            assert len(other.questions) == 1
            app._cancel_all_questions()
            assert len(other.inbox.kept_questions()) == 1
    asyncio.run(run())
    assert [e["outcome"] for e in decisions()] == ["pending"] and not (repo / "a.txt").exists()


def test_an_answer_past_the_automatic_cap_is_kept_and_shown(code_chat):
    made = code_chat(tool_call("run_command", command="touch a.txt"), "It waits.")
    chat = made.chat

    async def run():
        app = ModulusTerminalApp(chat)
        async with app.run_test(size=(100, 30)) as pilot:
            task = chat.tasks.current
            task.inbox.deliver("[automatic] wake-up: go on")
            await _until(lambda: made.answers and not app._focused_task_busy())
            task.inbox.max_turns_per_hour = 1
            await pilot.press("x")
            await pilot.press("1")
            shown = "\n".join(str(item) for item in task.transcript)
            assert "automatic turns are paused" in shown and "allowed this: touch a.txt" in shown
            with with_inbox(task.inbox):
                assert shell._approve("touch a.txt") is None
    asyncio.run(run())


def test_a_yes_holds_once_and_the_longer_ones_as_always(inbox):
    with unattended():
        for answer in ("yes", "yes, for this session"):
            assert "not done" in (shell._approve("touch a.txt") or "")
            assert "allowed this: touch a.txt" in _answer(inbox, answer)
            assert shell._approve("touch a.txt") is None
        assert shell._approve("touch b.txt") is None            # the session's answer covers `touch`
        shell._approve("mkdir c.d")
        _answer(inbox, "yes, always in every project")
        assert shell._approve("mkdir other.d") is None and "mkdir" in saved_rules.user_rules_file().read_text()
        # The yes was for one action, not for others like it
        shell._approve("make a")
        _answer(inbox, "yes")
        assert "not done" in (shell._approve("make b") or "")


def test_a_no_in_the_persons_words_reaches_the_agent(inbox):
    with unattended():
        shell._approve("touch a.txt")
        _answer(inbox, "use the tmp folder")
        assert inbox.got[0].startswith("[automatic] The person answered") and "use the tmp folder" in inbox.got[0]
        assert "not done" in (shell._approve("touch a.txt") or "")     # nothing was allowed
    assert decisions()[1]["person"] == "other"


def test_answering_the_same_question_live_settles_the_kept_one(inbox, monkeypatch):
    monkeypatch.setenv("CODE_APPROVALS", "ask")
    with unattended():
        shell._approve("touch a.txt")
    with asking(lambda question, choices: "yes"):
        assert shell._approve("touch a.txt") is None
    assert not inbox.box.kept_questions()


@pytest.mark.parametrize("policy", ["deny", "classifier"])
def test_hard_limits_are_never_left_waiting(inbox, monkeypatch, policy):
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", policy)
    asked = scripted_classifier(monkeypatch, "allow")
    with unattended():
        assert "dangerous" in (shell._approve("git reset --hard") or "")
        assert "wasn't allowed" in (permissions.permit(paths.secrets_action(".env")) or "")
    assert not inbox.box.kept_questions() and not asked
    assert [e["outcome"] for e in decisions()] == ["declined", "declined"]


def test_the_classifier_policy_allows_or_leaves_the_question(inbox, monkeypatch):
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", "classifier")
    scripted_classifier(monkeypatch, "allow")
    with unattended():
        assert shell._approve("touch a.txt") is None and not inbox.box.kept_questions()
        asked = scripted_classifier(monkeypatch, "ask", "it pushes")
        assert "not done" in (shell._approve("git push") or "")
        assert "not done" in (shell._approve("git push") or "")
    assert len(inbox.box.kept_questions()) == 1 and len(asked) == 1
    assert decisions()[-1]["outcome"] == "pending" and decisions()[-1]["classifier"]["answer"] == "ask"


def test_with_no_chat_to_come_back_to_an_unattended_action_is_declined(repo, monkeypatch):
    monkeypatch.setenv("UNATTENDED_APPROVAL_POLICY", "deny")
    with unattended():
        refused = shell._approve("touch a.txt") or ""
        with pytest.raises(ValueError, match="no one can answer"):
            session_tools.ask_user("Which one?")
    assert "no one can approve it here" in refused and "/permissions mode allow" in refused
    assert decisions()[-1]["outcome"] == "declined"


def test_the_agents_own_question_waits_and_its_answer_names_it(inbox):
    with unattended():
        for _ in range(2):
            assert "waiting for them" in session_tools.ask_user("Which database?", ["sqlite", "postgres"])
    assert [q.choices for q in inbox.box.kept_questions()] == [["sqlite", "postgres"]]
    _answer(inbox, "postgres")
    assert inbox.got == ["[automatic] The person answered a question you left for them.\n\n"
                         "Question: Which database?\n\nAnswer: postgres"]


@pytest.mark.parametrize("answer, told", [
    ("yes, run it in a worktree", "said yes to a hand-over you left for them. Do it now: run the tests"),
    ("no, just answer from reading", "it wasn't a yes: no, just answer from reading")])
def test_a_hand_over_waits_for_the_person_and_is_not_made_meanwhile(inbox, answer, told):
    request = Request("do the tests pass?")
    with unattended(), answering(request, Agent("code_ask", ScriptedLLM(), "p")):
        for _ in range(2):
            with pytest.raises(ValueError, match="not handed over yet.*waiting"):
                session_tools.hand_over("run the tests")
    assert len(inbox.box.kept_questions()) == 1
    _answer(inbox, answer)
    [message] = inbox.got
    assert message.startswith("[automatic]") and told in message and "do the tests pass?" in message


def test_insights_count_a_question_that_waited(inbox):
    from modulus.core.insights import Report, load_decisions

    with unattended():
        for command, answer in (("touch a", "yes"), ("mkdir b", "no"), ("make c", None)):
            shell._approve(command)
            if answer:
                _answer(inbox, answer)
    report = Report()
    report.add_decisions(load_decisions(decision_log.decisions_file()))
    counts = report._approvals()
    assert (counts["decisions"], counts["asked_person"], counts["pending"], counts["pending_unanswered"]) == (2, 2, 3, 1)
    assert "3 questions waited for the person to be back, 1 of them" in report.approvals_summary()


def test_a_restarted_chat_lists_what_was_still_open(repo, monkeypatch):
    from modulus.core.sessions.store import session_tasks

    monkeypatch.setenv("MODULUS_CWD", str(repo))
    monkeypatch.delenv("UNATTENDED_APPROVAL_POLICY", raising=False)
    first = make_chat()
    with with_inbox(first._ensure_task_inbox(first.tasks.current)), unattended():
        shell._approve("touch a.txt")
    assert "touch a.txt" in session_tasks("code", str(repo), "sess1")[0]["questions"][0]
    second = make_chat()
    second._restore_tasks()
    shown = "\n".join(str(item) for item in second.tasks.current.transcript)
    assert "not answered before modulus closed" in shown and "touch a.txt" in shown
