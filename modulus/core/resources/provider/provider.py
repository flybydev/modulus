# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
from abc import ABC, abstractmethod
from typing import Any

# Creating a provider's shared client, one at a time: agents working in parallel (forks of one agent) all
# ask for it on their first call, and a client made twice is closed when the spare is garbage-collected,
# under the requests already using it ("Cannot send a request, as the client has been closed")
_connecting = threading.RLock()


class Provider(ABC):
    _client: Any = None

    def __init__(self):
        self.connected = False

    @abstractmethod
    def connect(self):
        self.connected = True

    def shared_client(self):
        """The provider's client, made on first use by connect() (which sets self._client), once."""
        if getattr(self, "_client", None) is None:
            with _connecting:
                if getattr(self, "_client", None) is None:
                    self.connect()
        return self._client

    def reset(self) -> None:
        """Drop the client, so the next call makes a new one and reads credentials again (after signing in)."""
        with _connecting:
            self._client = None

    def sign_in_hint(self) -> str:
        """How to fix a refused sign-in, for the person: a command to run or the setting to check."""
        return "check the api_key on its [provider] block"
