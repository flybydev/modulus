# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
from abc import ABC, abstractmethod
from collections.abc import Hashable
from dataclasses import dataclass, field
from typing import Any

# Creating a provider's shared client, one at a time: agents working in parallel (forks of one agent) all
# ask for it on their first call, and a client made twice is closed when the spare is garbage-collected,
# under the requests already using it ("Cannot send a request, as the client has been closed")
_connecting = threading.RLock()


@dataclass(frozen=True)
class PlanLimit:
    """One limit of a subscription plan, and how much of it is used."""
    name: str
    percent: float
    # When it starts over, and when this was true (both seconds since the epoch)
    resets_at: float | None
    seen_at: float


@dataclass(frozen=True)
class PlanUsage:
    """A provider's plan limits. `reason` says why there are none, or why they're only the ones seen earlier."""
    limits: list[PlanLimit] = field(default_factory=list)
    reason: str = ""


class Provider(ABC):
    _client: Any = None
    # Whether the models run on a server of the person's own, so nobody is paid by token
    self_hosted = False

    def __init__(self, api_key: str | None = None, params: dict | None = None):
        self.connected = False
        self.api_key = api_key
        self._client = None
        self.params = {} if params is None else params

    def get_client(self):
        """The provider's shared client, made on first use."""
        return self.shared_client()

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

    def title(self) -> str:
        """The provider's name for the person."""
        return type(self).__name__.removesuffix("Provider")

    def account(self) -> Hashable:
        """The same for providers whose plan_usage() is the same: every agent has a provider object of its own."""
        return type(self).__name__, self._own_url()

    def plan_usage(self) -> PlanUsage:
        """
        How much of a subscription plan's limits is used. May take a few seconds and doesn't raise: a provider that
        can't tell says why in `reason`. By default there's no plan.
        """
        if self.self_hosted:
            return PlanUsage(reason="no plan limits, it runs on your own server")
        # A base_url may lead anywhere, a server at home included
        return PlanUsage(reason="no plan limits" if self._own_url() else "no plan limits, it's paid by token")

    def _own_url(self) -> bool:
        return bool((getattr(self, "params", None) or {}).get("base_url"))

    def sign_in_hint(self) -> str:
        """How to fix a refused sign-in, for the person: a command to run or the setting to check."""
        return "check the api_key on its [provider] block"
