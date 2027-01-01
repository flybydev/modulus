# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The `models` tool: what the providers set up in this project offer now, so an agent can check a model it doesn't know.

Agents name it by this file, not through functions/code.py: Modulus Flow's builder doesn't need the code agent's tools.
"""
import re
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Annotated, Any
from urllib.parse import unquote

from modulus.core.resources.tool import function

# How long the providers may take, all asked at once (seconds)
WAIT = 8.0
# The most models without a price that are named for one provider
SHOWN = 100
# What the models of a provider that couldn't be asked are called, to find them among the known prices
FAMILY = {"anthropic": "claude-", "anthropic-vertex": "claude-", "claude_code": "claude-", "gemini": "gemini-",
          "vertex": "gemini-"}


@dataclass
class _Provider:
    config: Any                 # its ProviderConfig, with every reference resolved
    # The models this project's agents use from it
    used: set[str] = field(default_factory=set)
    # What it lists, or why it couldn't be asked
    answer: list[str] | str = f"no answer within {WAIT:g} seconds"

    @property
    def label(self) -> str:
        """Its type, and its address when it has one of its own: without a login or a query, which can hold secrets."""
        url, _, query = str(self.config.params.get("base_url") or "").partition("?")
        # With an @ after the ?, it can't be told where a login ends: no address then
        address = "" if "@" in query else url.rpartition("@")[2].rpartition("://")[2]
        return self.config.type + (f" at {address}" if address else "")

    def secrets(self) -> list[str]:
        params = self.config.params
        found = [str(v) for k, v in params.items() if re.search("key|token|secret|password", k, re.IGNORECASE)]
        url, _, query = str(params.get("base_url") or "").partition("?")
        login = re.search(r"//(.*)@", url)
        found += [query, (login[1].partition(":")[2] or login[1]) if login else ""]
        return [s for secret in (self.config.api_key, *found) if secret for s in (secret, unquote(secret))]

    def ask(self) -> None:
        from modulus.core.build import build_providers
        from modulus.core.setup_detect import UNLISTED, error_without_secrets, list_models

        kind = self.config.type
        if kind in UNLISTED:
            self.answer = UNLISTED[kind]
            return
        try:
            # Google's client sends this as the request's deadline, and Google can refuse one under 10 seconds. The
            # tool answers after WAIT all the same
            config = replace(self.config, params={**self.config.params, "timeout": max(WAIT, 10), "max_retries": 0})
            provider = build_providers({"provider": {"asked": config}})["asked"]
            self.answer = list(dict.fromkeys(list_models(kind, provider, WAIT)))
        except Exception as e:
            self.answer = error_without_secrets(e, *self.secrets())


def _set_up() -> tuple[list[_Provider], dict[str, dict[str, float]]]:
    """The providers of this project's agents, in every profile, and those it has a key for; and its [prices]."""
    from modulus.core.build import provider_key, resolve_value
    from modulus.core.models import ProviderConfig
    from modulus.core.project import load_project
    from modulus.core.resources.registry import BACKENDS

    found: dict[str, _Provider] = {}

    def add(config, blocks: dict[str, Any]) -> None:
        name = config.name
        params = {k: resolve_value(v, blocks) for k, v in config.params.items()}
        config = ProviderConfig("asked", config.type, provider_key(config, blocks),
                                {k: v for k, v in sorted(params.items()) if v not in (None, "")})
        provider = found.setdefault(repr(config), _Provider(config))
        # One that still starts with @ is a reference to something that isn't set
        provider.used |= {llm.model for llm in blocks.get("llm", {}).values()
                          if llm.provider == name and not llm.model.startswith("@")}

    base = load_project(".")
    for project in (base, *(load_project(".", profile=p) for p in base.vars.profiles)):
        for agent in project.agents:
            blocks = project.agent_resources(agent)
            for config in blocks.get("provider", {}).values():
                add(config, blocks)
    blocks = {"vars": {"vars": base.vars}}
    for kind in BACKENDS:
        config = ProviderConfig("asked", kind)
        if provider_key(config, blocks) and all(p.config.type != kind for p in found.values()):
            add(config, blocks)
    return list(found.values()), base.vars.prices or {}


def _lines(provider: _Provider, part: str, prices: dict[str, dict[str, float]]) -> list[str]:
    from modulus.core.resources.llm.prices import DEFAULT_PRICES, price_for

    answer = provider.answer    # read once: a late one can still come in
    if isinstance(answer, str):
        family = FAMILY.get(provider.config.type)
        names = sorted(provider.used | {m for m in {**DEFAULT_PRICES, **prices} if family and m.startswith(family)})
        head = f"{provider.label}: couldn't be asked ({answer}). Modulus knows of"
    else:
        names, head = answer, f"{provider.label}: lists"
    shown = [n for n in names if part in n.lower()]
    lines = [f"{head} {len(names)} model{'' if len(names) == 1 else 's'}"
             + (f", {len(shown)} with \"{part}\" in the name" if part else "")]
    unpriced = []
    for model in shown:
        price = price_for(model, {}, prices)
        if price:
            lines.append(f"- {model}: ${price['input']:g} in, ${price['output']:g} out")
        else:
            unpriced.append(model)
    if unpriced:
        more = len(unpriced) - SHOWN
        lines.append(f"- no price known: {', '.join(unpriced[:SHOWN])}"
                     + (f" and {more} more (filter by part of a name)" if more > 0 else ""))
    return lines


@function("List the models this project's providers offer now, with their prices. "
          "Use it to check a model name you don't recognize or are about to write.", read_only=True)
def models(only: Annotated[str, "A provider type (openai) or part of a model's name"] = "") -> str:
    from modulus.core.resources.registry import BACKENDS

    providers, prices = _set_up()
    part = only.strip().lower()
    if part in BACKENDS:
        kinds = sorted({p.config.type for p in providers})
        providers, part = [p for p in providers if p.config.type == part], ""
        if not providers:
            return f"{only.strip()} isn't set up in this project. Set up: {', '.join(kinds) or 'none'}"
    # Daemon threads: one that hangs is left behind, and doesn't keep Modulus from closing
    threads = [threading.Thread(target=p.ask, daemon=True) for p in providers]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + WAIT
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    return "\n".join(["Prices are dollars per million tokens. A model that isn't listed here may still exist.",
                      *(line for p in providers for line in ("", *_lines(p, part, prices)))])
