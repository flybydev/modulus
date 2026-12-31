# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What went wrong with a model call: the provider's trouble, worth another try, or a sign-in that has to be renewed."""

import re
import threading
import time
from typing import Any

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
