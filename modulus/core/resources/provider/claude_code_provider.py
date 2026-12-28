# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Claude Code as a provider: the `claude` program on this machine, signed in with its own login (`claude /login`)
or ANTHROPIC_API_KEY, runs the model. See ClaudeCodeLLM for how a model call goes through it.

The plan's limits (plan_usage) come from the program too, never from its OAuth token: Claude Code answers a
`get_usage` control request on its stream-json input without calling a model. That request is the one behind the Agent
SDK's experimental usage method, so its answer may change shape: whatever isn't as expected is left out. When it can't
be asked, the newest rate limit events of requests that ran anyway stand in.
"""
import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Hashable
from datetime import datetime
from typing import Any

from .provider import PlanLimit, PlanUsage, Provider

# Credentials in the environment that Claude Code uses instead of its own login, so calls are billed to them
BILLED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# How long `claude auth status` may take (seconds)
STATUS_TIMEOUT = 15
# How long plan_usage may take in all (seconds): `modulus send` waits 5 for a command's output
USAGE_TIMEOUT = 4.0
# Claude Code's names for the plan's limits, in the order its own /usage shows them
WINDOWS = {"five_hour": "Current session", "seven_day": "Current week (all models)",
           "seven_day_opus": "Current week (Opus)", "seven_day_sonnet": "Current week (Sonnet)"}

# Whether each `claude` program is signed in with a subscription: asked once per process, for every agent using it
_subscriptions: dict[str, bool] = {}
_subscriptions_lock = threading.Lock()
# The newest of each limit that requests' rate limit events named, for each `claude` program
_seen_limits: dict[str, dict[str, PlanLimit]] = {}
_seen_limits_lock = threading.Lock()


def _ask_subscription(program: str, timeout: float | None = None) -> bool | None:
    """
    Whether `claude auth status` says a claude.ai subscription pays; None while signed out. When it can't be told
    (an older Claude Code, another cloud's login) the answer is False: a cost shown too high is safer for budgets.
    """
    try:
        # Outside the project: its settings aren't loaded for requests either
        done = subprocess.run([program, "auth", "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=STATUS_TIMEOUT if timeout is None else timeout, cwd=tempfile.gettempdir())
        status = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if not isinstance(status, dict):
        return False
    if status.get("loggedIn") is False:
        return None
    return status.get("authMethod") == "claude.ai" and status.get("apiProvider", "firstParty") == "firstParty"


def _ask_usage(program: str, timeout: float) -> dict[str, Any] | str:
    """Claude Code's answer to a get_usage control request, or why there is none. No prompt is sent: no model runs."""
    args = [program, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--tools", "", "--setting-sources", "", "--strict-mcp-config", "--no-session-persistence"]
    # skip_behaviors: without it, Claude Code reads every transcript of the last week first
    request = {"type": "control_request", "request_id": "usage",
               "request": {"subtype": "get_usage", "skip_behaviors": True}}
    try:
        process = subprocess.Popen(args, cwd=tempfile.gettempdir(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    except OSError:
        return "couldn't be started"
    assert process.stdin is not None and process.stdout is not None
    late = threading.Event()

    def give_up() -> None:
        late.set()
        process.kill()
    timer = threading.Timer(timeout, give_up)
    timer.daemon = True
    timer.start()
    try:
        with contextlib.suppress(OSError):    # it stopped before reading: its output ends too
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "control_response":
                continue
            response = event.get("response")
            if not isinstance(response, dict) or response.get("request_id") != "usage":
                continue
            answer = response.get("response")
            if response.get("subtype") == "success" and isinstance(answer, dict):
                return answer
            return "this version can't tell its plan limits (try `claude update`)"
        if late.is_set():
            return f"no answer about its plan limits within {timeout:g}s"
        return "stopped without telling its plan limits (try `claude update`)"
    finally:
        timer.cancel()
        process.terminate()
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        with contextlib.suppress(OSError):
            process.stdin.close()
        process.stdout.close()


def _number(value: Any) -> float | None:
    """A number that can be a share or a time, else None (missing, text, negative, NaN)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < 1e11:
        return None
    return float(value)


def _timestamp(value: Any) -> float | None:
    """An ISO 8601 time as seconds since the epoch; None without its time zone, which would have to be guessed."""
    try:
        when = datetime.fromisoformat(value)
        return when.timestamp() if when.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _read_limits(windows: Any) -> list[PlanLimit]:
    """The limits in get_usage's `rate_limits`: those with a name and a percentage."""
    if not isinstance(windows, dict):
        return []
    scoped = windows.get("model_scoped")
    named = [(name, windows.get(key)) for key, name in WINDOWS.items()]
    named += [(f"Current week ({w['display_name']})", w) for w in (scoped if isinstance(scoped, list) else [])
              if isinstance(w, dict) and isinstance(w.get("display_name"), str) and w["display_name"].strip()]
    limits: dict[str, PlanLimit] = {}
    for name, window in named:
        if not isinstance(window, dict):
            continue
        percent = _number(window.get("utilization"))
        if percent is not None:
            limits.setdefault(name, PlanLimit(name, percent, _timestamp(window.get("resets_at")), time.time()))
    return list(limits.values())


class ClaudeCodeProvider(Provider):
    def __init__(self, api_key: str | None = None, params: dict | None = None):
        super().__init__()
        self.api_key = api_key
        self.params = params or {}
        # The program to run: `command` on the [provider] block, else `claude` on PATH
        self.command = str(self.params.get("command") or "claude")

    def connect(self):
        super().connect()
        found = shutil.which(os.path.expanduser(self.command))
        if found is None:
            raise FileNotFoundError(f"Claude Code isn't installed here ({self.command!r} isn't on PATH): install it "
                                    "from https://claude.com/claude-code, or set `command` on the [provider] block")
        self._client = found

    def program(self) -> str:
        """The `claude` executable's path."""
        return self.shared_client()

    def subscription(self) -> bool:
        """Whether calls are covered by a claude.ai subscription rather than billed. The first call asks `claude`."""
        if any(os.environ.get(name) for name in BILLED_ENV):
            return False
        program = self.program()
        with _subscriptions_lock:
            if program not in _subscriptions:
                answer = _ask_subscription(program)
                if answer is None:
                    return False
                _subscriptions[program] = answer
            return _subscriptions[program]

    def known_subscription(self) -> bool:
        """subscription() as far as it's known, without running anything: for screens that can't wait."""
        if any(os.environ.get(name) for name in BILLED_ENV):
            return False
        # Before this agent's first call there's no client, but another agent may have asked the same program
        return _subscriptions.get(self._client or shutil.which(os.path.expanduser(self.command)) or "", False)

    def reset(self) -> None:
        # Signing in again may change who pays
        with _subscriptions_lock:
            _subscriptions.pop(self._client or "", None)
        with _seen_limits_lock:
            _seen_limits.pop(self._client or "", None)
        super().reset()

    def title(self) -> str:
        return "Claude Code"

    def account(self) -> Hashable:
        return type(self).__name__, shutil.which(os.path.expanduser(self.command)) or self.command

    def note_rate_limit(self, info: Any) -> None:
        """Keep what a request's rate limit event says of one limit: its share used (0 to 1) and its reset time."""
        if not isinstance(info, dict):
            return
        kind, used = info.get("rateLimitType"), _number(info.get("utilization"))
        if not isinstance(kind, str) or kind not in WINDOWS or used is None:
            return
        limit = PlanLimit(WINDOWS[kind], used * 100, _number(info.get("resetsAt")), time.time())
        with _seen_limits_lock:
            _seen_limits.setdefault(self.program(), {})[kind] = limit

    def plan_usage(self) -> PlanUsage:
        if any(os.environ.get(name) for name in BILLED_ENV):
            return PlanUsage(reason="no plan limits, an API key in the environment pays")
        try:
            program = self.program()
        except FileNotFoundError:
            return PlanUsage(reason=f"not installed here ({self.command!r} isn't on PATH)")
        deadline = time.monotonic() + USAGE_TIMEOUT
        answer = _ask_usage(program, USAGE_TIMEOUT)
        if isinstance(answer, dict):
            if answer.get("rate_limits_available") is False:
                # The same answer when signed out and when an API key or another cloud pays
                signed_in = _ask_subscription(program, max(deadline - time.monotonic(), 0.1))
                return PlanUsage(reason="signed out, run `claude /login`" if signed_in is None
                                 else "no plan limits for this login")
            limits = _read_limits(answer.get("rate_limits"))
            if limits:
                return PlanUsage(limits)
            answer = "gave no plan limits"
        now = time.time()
        with _seen_limits_lock:
            seen = dict(_seen_limits.get(program, {}))
        # A limit that has started over since says nothing about now
        return PlanUsage([seen[k] for k in WINDOWS if k in seen and (seen[k].resets_at or now) >= now], answer)

    def sign_in_hint(self) -> str:
        return "run `claude /login` in a terminal (or `! claude /login` at the Modulus prompt)"
