# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A model call that fails: tried again, handed to the model's fallback, or waiting for someone to sign in, and when it ends."""
import threading

import pytest

from modulus.core.resources.agent import Agent, Stopped, model_errors
from modulus.core.resources.agent.model_errors import SignInExpired
from modulus.core.resources.human import unattended
from modulus.core.resources.tool import Function
from tests.support.fakes import ScriptedLLM, look


class Overloaded(Exception):
    status_code = 529


class SignedOut(Exception):
    status_code = 401


def fails(error):
    def reply():
        raise error
    return reply


@pytest.fixture
def waits(monkeypatch):
    """The waits before another try, in seconds, which take no time."""
    waited = []
    monkeypatch.setattr(model_errors, "_wait_to_retry", lambda seconds, cancel: waited.append(seconds) or False)
    return waited


class OtherProvidersLLM(ScriptedLLM):
    pass


@pytest.mark.parametrize("fallback, kept", [(ScriptedLLM("done"), True), (OtherProvidersLLM("done"), False)],
                         ids=["the same provider's", "another provider's"])
def test_only_a_fallback_of_the_same_provider_gets_turns_as_they_were_returned(fallback, kept):
    first = look(1)
    first.raw = {"provider": "scripted", "content": "a signed thought"}
    llm = ScriptedLLM(first, fails(Overloaded("overloaded")))
    llm.fallback = fallback
    agent = Agent("a", llm, tools={"look": Function("look", lambda n: "page", "look")})
    assert agent.message("go") == "done"
    assert fallback.messages[0][1].raw == (first.raw if kept else None)


class TimedLLM(ScriptedLLM):
    def chat(self, messages, timeout=None, **options):
        return super().chat(messages, **options)


def test_a_retry_that_would_come_after_the_time_limit_isnt_waited_for(monkeypatch, waits):
    monkeypatch.setattr(model_errors, "MODEL_RETRY_DELAYS", (30.0,))
    with pytest.raises(Overloaded):
        Agent("a", TimedLLM(fails(Overloaded("overloaded")), "late")).message("go", timeout=10)
    assert waits == []


def test_waiting_for_a_retry_isnt_a_stall(monkeypatch):
    monkeypatch.setattr(model_errors, "MODEL_RETRY_DELAYS", (0.4,))
    agent = Agent("a", ScriptedLLM(fails(Overloaded("overloaded")), "done"), stall_timeout=0.1)
    assert agent.message("go") == "done"
    assert not any("no progress" in w for w in agent.last_warnings)


def test_a_reply_still_streaming_at_the_time_limit_is_cut_off():
    class Slow(ScriptedLLM):
        def chat(self, messages, system=None, tools=None, on_delta=None, timeout=None):
            for _ in range(200):
                on_delta("text", "word ")
                threading.Event().wait(0.01)
            return super().chat(messages, system, tools)

    agent = Agent("a", Slow("late"))
    agent.on_event = lambda event: None
    with pytest.raises(TimeoutError, match="timed out after 0.05s"):
        agent.message("go", timeout=0.05)


def test_a_stop_that_closes_the_connection_is_a_stop_and_keeps_what_was_written():
    class Cut(ScriptedLLM):
        def chat(self, messages, system=None, tools=None, on_delta=None):
            on_delta("text", "The cause is ")
            agent.cancel.set()
            raise ConnectionError("closed")

    agent = Agent("a", Cut())
    agent.cancel = threading.Event()
    with pytest.raises(Stopped):
        agent.message("go")
    assert agent.last_turns[-1]["text"] == "The cause is"


def test_an_unattended_helper_waits_for_a_sign_in_only_so_long(monkeypatch, waits):
    monkeypatch.setattr(model_errors, "SIGN_IN_POLL", 30.0)
    monkeypatch.setattr(model_errors, "SIGN_IN_WAIT", 90.0)
    agent = Agent("a", ScriptedLLM(*[fails(SignedOut("signed out"))] * 4, "too late"))
    with unattended(), pytest.raises(SignInExpired):
        agent.message("go")
    assert waits == [30.0] * 3 and len(agent.last_warnings) == 1
