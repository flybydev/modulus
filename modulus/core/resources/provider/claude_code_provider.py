# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Claude Code as a provider: the `claude` program on this machine, signed in with its own login (`claude /login`)
or ANTHROPIC_API_KEY, runs the model. See ClaudeCodeLLM for how a model call goes through it.
"""
import json
import os
import shutil
import subprocess
import tempfile
import threading

from .provider import Provider

# Credentials in the environment that Claude Code uses instead of its own login, so calls are billed to them
BILLED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
# How long `claude auth status` may take (seconds)
STATUS_TIMEOUT = 15

# Whether each `claude` program is signed in with a subscription: asked once per process, for every agent using it
_subscriptions: dict[str, bool] = {}
_subscriptions_lock = threading.Lock()


def _ask_subscription(program: str) -> bool | None:
    """
    Whether `claude auth status` says a claude.ai subscription pays; None while signed out. When it can't be told
    (an older Claude Code, another cloud's login) the answer is False: a cost shown too high is safer for budgets.
    """
    try:
        # Outside the project: its settings aren't loaded for requests either
        done = subprocess.run([program, "auth", "status"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=STATUS_TIMEOUT, cwd=tempfile.gettempdir())
        status = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if not isinstance(status, dict):
        return False
    if status.get("loggedIn") is False:
        return None
    return status.get("authMethod") == "claude.ai" and status.get("apiProvider", "firstParty") == "firstParty"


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
        return not any(os.environ.get(name) for name in BILLED_ENV) and _subscriptions.get(self._client or "", False)

    def reset(self) -> None:
        # Signing in again may change who pays
        with _subscriptions_lock:
            _subscriptions.pop(self._client or "", None)
        super().reset()

    def sign_in_hint(self) -> str:
        return "run `claude /login` in a terminal (or `! claude /login` at the Modulus prompt)"
