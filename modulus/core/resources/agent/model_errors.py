# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What went wrong with a model call: the provider's trouble, worth another try, or a sign-in that has to be renewed. Attempts
decides what is tried after it.
"""

import re
import threading
import time
from typing import TYPE_CHECKING, Any

from modulus.core.resources.agent.conversation import rebuild_turns
from modulus.core.resources.agent.stopping import Stopped
from modulus.core.resources.human import ask_user, can_ask, is_unattended
from modulus.core.text import clip

if TYPE_CHECKING:
    from modulus.core.resources.agent.run import AgentRun

# Errors after which a model's fallback is tried (`fallback` on an [llm] block): overloaded, rate limited,
# a server error or a connection that failed or stalled. Not errors in the request itself (a 400)
RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
RETRYABLE_NAMES = ("Timeout", "Connection", "Overloaded", "RateLimit", "ServiceUnavailable", "InternalServer",
                   "Stall", "ServerError", "DeadlineExceeded", "ResourceExhausted", "Unavailable", "APIStatusError")


def worth_retrying(error: BaseException) -> bool:
    """Whether a model call's error is the provider's trouble (try another model) rather than the request's."""
    for e in (error, error.__cause__):
        if e is None:
            continue
        status = getattr(e, "status_code", None) or getattr(e, "code", None) or getattr(getattr(e, "response", None), "status_code", None)
        if isinstance(status, int) and status in RETRYABLE_STATUS:
            return True
        if isinstance(status, int) and 400 <= status < 500:
            return False
        if any(n in type(e).__name__ for n in RETRYABLE_NAMES) or isinstance(e, (ConnectionError, OSError)):
            return True
    return False


# A refused or expired sign-in, by the error's class name or its words (401 counts by status; 403 only by words,
# since it also means a project without access, which signing in again doesn't fix)
SIGN_IN_NAMES = ("Authentication", "Unauthenticated", "RefreshError", "DefaultCredentialsError", "ReauthFailError")
SIGN_IN_WORDS = re.compile(r"invalid_grant|reauthenticat|token (?:has )?(?:been )?expired|expired or (?:been )?revoked|"
                           r"invalid authentication credentials|unauthenticated|credentials (?:have )?expired|"
                           r"oauth token|invalid x-api-key|invalid api.?key", re.IGNORECASE)
# How often an unattended helper tries again while waiting for someone to sign in, and for how long at most
SIGN_IN_POLL = 30.0
SIGN_IN_WAIT = 900.0


class SignInExpired(RuntimeError):
    """A model call refused for its sign-in, with no one to ask: says how to sign in again."""


def sign_in_refused(error: BaseException) -> bool:
    """Whether a model call failed because its credentials expired or were refused (sign in again to fix it)."""
    for e in (error, error.__cause__):
        if e is None:
            continue
        status = getattr(e, "status_code", None) or getattr(e, "code", None) or getattr(getattr(e, "response", None), "status_code", None)
        if status == 401 or any(n in type(e).__name__ for n in SIGN_IN_NAMES):
            return True
        if (status in (None, 403) or not isinstance(status, int)) and SIGN_IN_WORDS.search(str(e)):
            return True
    return False


def _sign_in_hint(llm: Any) -> str:
    provider = getattr(llm, "provider", None)
    hint = getattr(provider, "sign_in_hint", None)
    # str(): a provider's hint is untyped here, and it ends up in a message either way
    return str(hint()) if callable(hint) else "check the provider's credentials"


def _reset_client(llm: Any) -> None:
    reset = getattr(getattr(llm, "provider", None), "reset", None)
    if callable(reset):
        reset()


# Waits before calling a model again after an error that's the provider's trouble (overloaded, rate limited, a
# dropped connection), when it has no fallback: a moment's outage shouldn't end a request, and with no one to
# ask (-p, evals, unattended sessions) it would lose the work done so far
MODEL_RETRY_DELAYS = (2.0, 5.0, 15.0, 30.0)
# The most a provider's retry-after may make it wait
MAX_RETRY_AFTER = 120.0


def _retry_delay(error: BaseException, attempt: int) -> float:
    """Seconds to wait before retry number `attempt` (0 first): the provider's retry-after, else the next delay."""
    for e in (error, error.__cause__):
        headers = getattr(getattr(e, "response", None), "headers", None)
        if headers is None:
            continue
        try:
            value = headers.get("retry-after")
            if value is not None:
                return min(MAX_RETRY_AFTER, max(0.0, float(value)))
        except (TypeError, ValueError, AttributeError):
            pass
    return MODEL_RETRY_DELAYS[min(attempt, len(MODEL_RETRY_DELAYS) - 1)]


def _wait_to_retry(seconds: float, cancel: "threading.Event | None") -> bool:
    """Wait before a retry; True when the request was stopped meanwhile."""
    if cancel is None:
        time.sleep(seconds)
        return False
    return cancel.wait(seconds)


class Attempts:
    """The tries of one model call. `llm` is the model to call next: the agent's own, then the fallbacks it has."""

    def __init__(self, run: "AgentRun", deadline: float | None):
        self._run = run
        self._deadline = deadline
        self._retries = 0
        self._waited_for_sign_in = 0.0
        self.llm: Any = run.agent.llm

    def again_after(self, error: Exception) -> bool:
        """
        Whether to call `llm` after this error, once whatever could help was done: a wait, or someone signing in or saying to
        try again. False: the error stands. Raises when the request ends with another error (Stopped, TimeoutError,
        SignInExpired).
        """
        # Each provider's own timeout error, as one kind of error
        if self._deadline is not None and time.monotonic() >= self._deadline and not isinstance(error, TimeoutError):
            raise self._run.guard.out_of_time() from error
        if worth_retrying(error) and (self._fall_back(error) or self._retry(error)):
            return True
        if sign_in_refused(error):
            self._wait_for_sign_in(error)
            return True
        return self._person_says_again(error)

    def _fall_back(self, error: Exception) -> bool:
        fallback = getattr(self.llm, "fallback", None)
        if fallback is None:
            return False
        self._run.warn(f"{self.llm.get_model()} failed ({type(error).__name__}: {str(error)[:120]}): this turn uses its "
                       f"fallback, {fallback.get_model()}")
        if type(fallback) is not type(self.llm):
            # Turns as another provider returned them (thinking blocks, signatures) can't be sent on
            rebuild_turns(self._run.messages)
        self.llm = fallback
        return True

    def _retry(self, error: Exception) -> bool:
        if self._retries >= len(MODEL_RETRY_DELAYS):
            return False
        delay = _retry_delay(error, self._retries)
        if not self._time_for(delay):
            return False
        self._retries += 1
        self._run.warn(f"{self._model_name()} failed ({type(error).__name__}: {str(error)[:120]}): retrying in {delay:g}s "
                       f"({self._retries} of {len(MODEL_RETRY_DELAYS)})")
        self._wait(delay, error)
        return True

    def _wait_for_sign_in(self, error: Exception) -> None:
        run, name, hint = self._run, self._model_name(), _sign_in_hint(self.llm)
        if can_ask():
            with run.guard.paused():
                choice = ask_user(f"The sign-in for {name} expired or was refused ({type(error).__name__}). To sign in "
                                  f"again, {hint}, then choose Retry: the request carries on where it stopped.",
                                  ["Retry", "Stop"])
            if run.guard.stopped or choice.strip().lower() != "retry":
                raise Stopped() from error
        elif is_unattended() and self._waited_for_sign_in < SIGN_IN_WAIT and self._time_for(SIGN_IN_POLL):
            # A helper in a chat: the person sees the warning, and the work waits for them
            if self._waited_for_sign_in == 0:
                run.warn(f"the sign-in for {name} expired or was refused: {hint}. Waiting up to "
                         f"{SIGN_IN_WAIT / 60:g} minutes, trying again every {SIGN_IN_POLL:g}s")
            self._wait(SIGN_IN_POLL, error)
            self._waited_for_sign_in += SIGN_IN_POLL
        else:
            raise SignInExpired(f"the sign-in for {name} expired or was refused "
                                f"({type(error).__name__}: {str(error)[:160]}): {hint}") from error
        _reset_client(self.llm)

    def _person_says_again(self, error: Exception) -> bool:
        if not can_ask():
            return False
        guard = self._run.guard
        with guard.paused():
            choice = ask_user(f"Model call failed ({self._model_name()}: {type(error).__name__}: "
                              f"{clip(str(error).strip(), 200)}). How would you like to proceed?",
                              ["Retry", "Stop"]).strip().lower()
        if guard.stopped or choice == "stop":
            raise Stopped() from error
        return choice == "retry"

    def _time_for(self, wait: float) -> bool:
        return self._deadline is None or time.monotonic() + wait < self._deadline

    def _wait(self, seconds: float, error: Exception) -> None:
        with self._run.guard.paused():
            stopped = _wait_to_retry(seconds, self._run.guard.cancel)
        if stopped:
            raise Stopped() from error

    def _model_name(self) -> str:
        return self.llm.get_model() if hasattr(self.llm, "get_model") else self._run.agent.name
