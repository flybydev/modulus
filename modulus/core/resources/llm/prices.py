# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What model calls cost, in US dollars per million tokens.

A model's price comes from, in order: price_input / price_output (and price_cached_input,
price_cache_write) on its [llm] block, the [prices] table in modulus.toml, then DEFAULT_PRICES.
Prices change: set them in modulus.toml when these are out of date, or for a model that isn't here.

    [prices]
    "gemini-3.5-flash" = { input = 0.5, output = 3.0, cached_input = 0.05 }
"""
import threading
from typing import Any

PRICE_KEYS = ("input", "output", "cached_input", "cache_write")
_warned_unpriced: set[str] = set()
_warned_lock = threading.Lock()

# Anthropic's first-party prices (December 2026). Cache writes are the 5-minute rate, 1.25x input (price_for has the
# one-hour rate); cache reads are Anthropic's published rate where it gives one, else 0.1x input. Claude on Vertex AI or Bedrock is
# priced by those platforms: set [prices] for it.
DEFAULT_PRICES: dict[str, dict[str, float]] = {
    "claude-fable-5-2": {"input": 8.0, "output": 40.0, "cached_input": 0.20, "cache_write": 10.0},
    "claude-fable-5-1": {"input": 10.0, "output": 50.0, "cached_input": 0.25, "cache_write": 12.5},
    "claude-opus-5-6": {"input": 4.0, "output": 20.0, "cached_input": 0.20, "cache_write": 5.0},
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cached_input": 0.20, "cache_write": 5.0},
    "claude-opus-5": {"input": 5.0, "output": 25.0, "cached_input": 0.50, "cache_write": 6.25},
    "claude-sonnet-5-6": {"input": 2.0, "output": 10.0, "cached_input": 0.10, "cache_write": 2.5},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cached_input": 0.10, "cache_write": 2.5},
    "claude-sonnet-5": {"input": 2.0, "output": 10.0, "cached_input": 0.20, "cache_write": 2.5},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cached_input": 0.01, "cache_write": 0.125},
    # Gemini 4 prices from the home project's modulus.toml; check against Vertex AI's pricing page.
    "gemini-4-hydrogen": {"input": 1.50, "output": 7.50},
    "gemini-4-neon": {"input": 3.00, "output": 15.00},
    "gemini-4-carbon": {"input": 4.00, "output": 20.00},
}


# What Anthropic charges to keep a prompt cached for an hour rather than 5 minutes, as a multiple of the input price
HOUR_CACHE_WRITE = 2.0


def price_for(model: str, params: dict[str, Any], prices: dict[str, dict[str, float]] | None = None
              ) -> dict[str, float] | None:
    """The model's prices per million tokens ({"input", "output", ...}), or None when unknown."""
    own = {k: params[f"price_{k}"] for k in PRICE_KEYS if isinstance(params.get(f"price_{k}"), (int, float))}
    if "input" in own and "output" in own:
        return own
    found = (prices or {}).get(model) or DEFAULT_PRICES.get(model)
    if found and model.startswith("claude-") and params.get("cache_ttl") == "1h":
        found = {**found, "cache_write": found["input"] * HOUR_CACHE_WRITE}
    return {**found, **own} if found else None


def cost(price: dict[str, float] | None, input_tokens: int | None, output_tokens: int | None,
         cached_input_tokens: int | None = None, cache_write_tokens: int | None = None) -> float | None:
    """
    Dollars for one model call. `input_tokens` is the whole prompt; the cached and cache-write
    tokens are the parts of it read from or written to the provider's prompt cache.
    """
    if price is None or input_tokens is None:
        return None
    cached, written = cached_input_tokens or 0, cache_write_tokens or 0
    fresh = max(0, input_tokens - cached - written)
    total = (fresh * price["input"] + (output_tokens or 0) * price["output"]
             + cached * price.get("cached_input", price["input"])
             + written * price.get("cache_write", price["input"]))
    return total / 1_000_000


def money(dollars: float | None) -> str:
    """$0.0042, $0.31, $12.50: enough digits to tell small calls apart."""
    if dollars is None:
        return "?"
    return f"${dollars:.4f}" if dollars < 0.1 else f"${dollars:.2f}"


def warn_unpriced(model: str) -> None:
    """Print a one-time warning when a budgeted run calls a model with no price."""
    if not model:
        return
    with _warned_lock:
        if model in _warned_unpriced:
            return
        _warned_unpriced.add(model)
    print(f"[modulus] warning: {model} has no price, so budgets count its calls as free: add it to [prices]")
