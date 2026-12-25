# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Claude Code as a provider: the `claude` program on this machine, signed in with its own login (`claude /login`)
or ANTHROPIC_API_KEY, runs the model. See ClaudeCodeLLM for how a model call goes through it.
"""
import os
import shutil

from .provider import Provider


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

    def sign_in_hint(self) -> str:
        return "run `claude /login` in a terminal (or `! claude /login` at the Modulus prompt)"
