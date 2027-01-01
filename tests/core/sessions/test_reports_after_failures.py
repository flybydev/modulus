# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Tests for when a coordinator is given reports again after turns that failed: later each time, until one goes well."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from modulus.core.sessions import reports
from modulus.core.sessions.reports import Report
from modulus.terminal.sessions import reporting
from tests.support.questions import pending_ids
from tests.support.sessions import BOSS, WORKER, chat_as

pytestmark = pytest.mark.usefixtures("quick_questions")


class Failing:
    """
    A coordinator on a clock the test moves, without its thread: `turns` has the minute and the text of each turn that was
    given reports. Its turns fail while `error` is set.
    """

    def __init__(self, monkeypatch):
        self.now, self.error, self.turns = 0.0, "the plan is used up", []
        self.stop, self.during = False, None
        start = time.time() + 60        # later than any report the test posts, so none is still settling
        monkeypatch.setattr(reporting, "time", SimpleNamespace(
            monotonic=lambda: self.now, time=lambda: start + self.now, strftime=time.strftime, localtime=time.localtime))
        self.chat = chat_as(BOSS)
        self.chat.deployment.push = self.push
        self.task = self.chat.tasks.current
        self.chat._ensure_task_inbox(self.task)
        self.reporting = self.chat.reporting = reporting.Reporting(self.chat, None)

    def push(self, _node, text, _session_id, _on_event, event):
        if "from sessions that report to this one" in text:
            self.turns.append((round(self.now / 60), text))
        if self.during is not None:
            self.during()
        if self.stop:
            event.cancel.set()
        elif self.error:
            event.error = {"message": self.error}

    def run(self, text):
        # Not on the main thread, which is the plain loop's path
        thread = threading.Thread(target=self.chat.run_request, args=(self.task, text), daemon=True)
        thread.start()
        thread.join(timeout=10)
        assert not thread.is_alive()

    def look(self):
        """What the reporting thread does each round, and the turns that come of it."""
        self.reporting._deliver()
        for _ in range(5):
            with self.chat._input_lock:
                text = reporting.next_queued(self.chat, self.task)
            if text is None:
                return
            self.run(text)
        raise AssertionError("the turns don't end")

    def minutes(self, count, each=lambda: None):
        for _ in range(count):
            self.now += 60
            each()
            self.look()

    def when(self):
        return [minute for minute, _ in self.turns]

    def said(self):
        return [str(getattr(line, "renderable", line)) for line in self.task.transcript
                if "reports are waiting" in str(getattr(line, "renderable", line))]


@pytest.fixture
def failing(live, monkeypatch):
    return Failing(monkeypatch)


def news(name):
    reports.post(Report(name, "outcome", BOSS, WORKER, f"{name} is merged."))


def question(name):
    reports.post(Report(name, "question", BOSS, WORKER, f"{name}?", standing=True))


def test_reports_come_later_after_each_failure_until_a_turn_goes_well(failing):
    news("one")
    failing.look()
    failing.minutes(95)
    assert failing.when() == [0, 1, 3, 7, 15, 31, 61, 91]
    assert all("one is merged." in text for _, text in failing.turns) and pending_ids() == ["one"]
    [said] = failing.said()
    assert "the plan is used up" in said
    assert time.strftime("%H:%M", reporting.time.localtime(reporting.time.time() - 94 * 60)) in said

    failing.error = ""
    failing.minutes(26)
    assert failing.when()[8:] == [121] and pending_ids() == []
    # The next run of failures starts at the first wait, and is said again
    failing.error = "signed out"
    failing.turns.clear()
    news("two")
    failing.look()
    failing.minutes(3)
    assert failing.when() == [121, 122, 124]
    assert len(failing.said()) == 2 and "signed out" in failing.said()[1]


def test_a_message_of_the_person_that_goes_well_brings_the_reports(failing):
    news("one")
    failing.look()
    failing.minutes(16)
    assert failing.when() == [0, 1, 3, 7, 15]
    failing.run("are you there?")           # it fails too
    failing.look()
    failing.error = ""
    for text in ("[automatic] wake-up: look", "[from session x task #1] hi", "[agent-started from task #1] look"):
        failing.run(text)
        failing.look()
    assert len(failing.turns) == 5
    failing.run("try again")
    failing.look()
    assert failing.when()[5:] == [16] and pending_ids() == []


def test_a_message_of_the_person_starts_the_waits_again(failing):
    news("one")
    failing.look()
    failing.minutes(16)
    failing.error = ""
    failing.run("hello")
    failing.error = "the plan is used up"
    failing.look()
    failing.minutes(3)
    assert failing.when()[5:] == [16, 17, 19] and pending_ids() == ["one"]


def test_new_reports_wait_with_the_others(failing):
    news("first")
    failing.look()
    names = iter(range(100))
    failing.minutes(32, lambda: news(f"news-{next(names)}"))
    assert failing.when() == [0, 1, 3, 7, 15, 31]
    assert "32 reports" in failing.turns[-1][1]


def test_a_report_that_comes_while_a_turn_fails_does_not_bring_the_next_one(failing):
    def another():
        news(f"during-{len(failing.turns)}")
        failing.reporting._deliver()
        assert failing.task.queued
    news("first")
    failing.during = another
    failing.look()
    failing.minutes(8)
    assert failing.when() == [0, 1, 3, 7]


def test_a_new_question_waits_five_minutes_at_most_and_only_once(failing):
    news("first")
    failing.look()
    failing.minutes(16)
    question("color")
    failing.minutes(40)
    # Without it, the try after 15 is at 31; once it was given, it waits like the rest
    assert failing.when() == [0, 1, 3, 7, 15, 20, 50]
    assert "color?" in failing.turns[5][1] and "first is merged." in failing.turns[5][1]


def test_new_questions_all_the_time_do_not_bring_the_fast_retries_back(failing):
    names = iter(range(100))
    question("first")
    failing.look()
    failing.minutes(23, lambda: question(f"question-{next(names)}"))
    assert failing.when() == [0, 1, 3, 7, 12, 17, 22]


def test_stopped_turns_do_not_make_the_waits_longer(failing):
    news("one")
    failing.stop = True
    failing.look()
    failing.minutes(4)
    assert failing.when() == [0, 1, 2, 3, 4] and failing.said() == [] and pending_ids() == ["one"]


def test_the_wait_stays_at_the_longest_after_any_number_of_failures():
    assert reporting._Failures(5000, 0.0).wait() == reporting.LONGEST_RETRY_SECONDS
