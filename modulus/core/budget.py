# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Monthly project budget ledger, backed by compare-and-swap writes in the project's StateStore.

Each UTC month has a ledger at `budget/<YYYY-MM>.json` holding total spend, whether the warning
threshold has been reported, and a map of idempotent per-step-round charges. Before each flow step
starts, a deployment run reads `[budget]` from `modulus.toml` (so a raised cap applies without a
restart) and waits with kind `"budget"` if the month's spend is at or over `monthly`.
"""
from __future__ import annotations

import contextvars
import json
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from modulus.core.resources.human import Waiting
from modulus.core.state.store import Conflict, StateStore

LEDGER_PREFIX = "budget/"
DEFAULT_WARN_AT = 0.8


@dataclass(frozen=True)
class BudgetConfig:
    monthly: float
    warn_at: float = DEFAULT_WARN_AT


@dataclass(frozen=True)
class _BudgetContext:
    root: Path
    store: StateStore
    run_id: str
    on_warn: Callable[[str], None] | None = None
    scope: tuple[str, ...] = ()


_budget_ctx: contextvars.ContextVar[_BudgetContext | None] = contextvars.ContextVar(
    "modulus_monthly_budget", default=None,
)


def current_month() -> str:
    """UTC month key, YYYY-MM."""
    return datetime.now(UTC).strftime("%Y-%m")


def ledger_key(month: str | None = None) -> str:
    return f"{LEDGER_PREFIX}{month or current_month()}.json"


def load_budget_config(root: Path | str | None) -> BudgetConfig | None:
    """Read `[budget]` from `modulus.toml` right now so a raised cap takes effect without a restart."""
    if root is None:
        return None
    path = Path(root) / "modulus.toml"
    if not path.is_file():
        return None
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    section = doc.get("budget")
    if not isinstance(section, dict) or not section:
        return None
    monthly = section.get("monthly")
    if not isinstance(monthly, (int, float)) or isinstance(monthly, bool) or monthly <= 0:
        return None
    warn_at = section.get("warn_at", DEFAULT_WARN_AT)
    if not isinstance(warn_at, (int, float)) or isinstance(warn_at, bool) or not (0 < warn_at < 1):
        warn_at = DEFAULT_WARN_AT
    return BudgetConfig(monthly=float(monthly), warn_at=float(warn_at))


def _parse_ledger(data: bytes, month: str) -> dict[str, Any]:
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    charges = parsed.get("charges")
    if not isinstance(charges, dict):
        charges = {}
    spent = parsed.get("spent", 0.0)
    if not isinstance(spent, (int, float)) or isinstance(spent, bool):
        spent = 0.0
    return {
        "month": str(parsed.get("month") or month),
        "spent": float(spent),
        "warned": bool(parsed.get("warned", False)),
        "charges": {str(k): float(v) for k, v in charges.items() if isinstance(v, (int, float)) and not isinstance(v, bool)},
    }


def get_spend(store: StateStore, month: str | None = None) -> float:
    """Return total dollars spent in `month` (default: current UTC month)."""
    m = month or current_month()
    entry = store.get(ledger_key(m))
    if entry is None:
        return 0.0
    return _parse_ledger(entry.data, m)["spent"]


def record_charge(
    store: StateStore,
    charge_id: str,
    amount: float,
    config: BudgetConfig | None = None,
    month: str | None = None,
) -> tuple[float, bool]:
    """
    Atomically add `amount` dollars to the month's ledger under `charge_id` using compare-and-swap.
    Idempotent: if `charge_id` was already recorded, returns `(spent, False)` without adding again.
    Returns `(new_spent, crossed_warn)` where `crossed_warn` is True only for the single write that
    takes the month's spend across `config.warn_at * config.monthly`.
    """
    m = month or current_month()
    key = ledger_key(m)
    if amount <= 0:
        return get_spend(store, m), False

    while True:
        entry = store.get(key)
        expected_gen = entry.generation if entry is not None else None
        ledger = _parse_ledger(entry.data, m) if entry is not None else {
            "month": m, "spent": 0.0, "warned": False, "charges": {},
        }
        rounded = round(float(amount), 6)
        existing = ledger["charges"].get(charge_id)
        if existing is not None and rounded <= existing:
            return ledger["spent"], False
        ledger["charges"][charge_id] = rounded
        ledger["spent"] = round(sum(ledger["charges"].values()), 6)
        crossed_warn = False
        if (
            config is not None
            and not ledger["warned"]
            and ledger["spent"] >= config.warn_at * config.monthly
        ):
            ledger["warned"] = True
            crossed_warn = True
        payload = json.dumps(ledger, ensure_ascii=False).encode("utf-8")
        try:
            store.put(key, payload, if_generation=expected_gen)
            return ledger["spent"], crossed_warn
        except Conflict:
            continue


@contextmanager
def budget_context(
    root: Path | None,
    store: StateStore,
    run_id: str,
    on_warn: Callable[[str], None] | None = None,
) -> Iterator[None]:
    """Install the active project budget ledger for the current deployment run."""
    if root is None:
        yield
        return
    token = _budget_ctx.set(_BudgetContext(root=Path(root), store=store, run_id=run_id, on_warn=on_warn))
    try:
        yield
    finally:
        _budget_ctx.reset(token)


@contextmanager
def budget_scope(segment: str) -> Iterator[None]:
    """Scope subflow step charges under the calling step and round so repeated subflow calls don't collide."""
    ctx = _budget_ctx.get()
    if ctx is None:
        yield
        return
    token = _budget_ctx.set(_BudgetContext(
        root=ctx.root,
        store=ctx.store,
        run_id=ctx.run_id,
        on_warn=ctx.on_warn,
        scope=(*ctx.scope, segment),
    ))
    try:
        yield
    finally:
        _budget_ctx.reset(token)


def has_active_budget() -> bool:
    """Whether the current run is inside a monthly project [budget]."""
    ctx = _budget_ctx.get()
    return ctx is not None and load_budget_config(ctx.root) is not None


def check_step_budget(step_name: str) -> None:
    """Before a flow step starts, raise `Waiting(kind='budget')` if the month's spend is at or over the cap."""
    ctx = _budget_ctx.get()
    if ctx is None:
        return
    cfg = load_budget_config(ctx.root)
    if cfg is None:
        return
    if get_spend(ctx.store) >= cfg.monthly:
        raise Waiting(wait_key="", question="", step=step_name, kind="budget")


def charge_step_budget(flow_name: str, step_name: str, round_num: int, cost: float) -> None:
    """Record a step's model cost in the month's ledger and notify once if `warn_at` is crossed."""
    if cost <= 0:
        return
    ctx = _budget_ctx.get()
    if ctx is None:
        return
    cfg = load_budget_config(ctx.root)
    prefix = ":".join((ctx.run_id, *ctx.scope, flow_name, step_name, str(round_num)))
    spent, crossed_warn = record_charge(ctx.store, prefix, cost, config=cfg)
    if crossed_warn and cfg is not None and ctx.on_warn is not None:
        pct = int(round(cfg.warn_at * 100))
        ctx.on_warn(
            f"Monthly budget warning: ${spent:.2f} of ${cfg.monthly:.2f} spent this month "
            f"({pct}% threshold reached)."
        )
