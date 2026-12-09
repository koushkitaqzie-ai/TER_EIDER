"""Loss-streak entry protections (StoplossGuard concept, natively ported).

A per-stop cooldown breaks a single stop -> re-enter -> stop cycle, but a
symbol that keeps stopping out slips through one cycle at a time. This
adds the missing layer: once enough *losing* hard stops close for a
symbol within a rolling lookback window, NEW entries on that symbol are
blocked until the window ages them out. Semantics mirror freqtrade's
StoplossGuard (trade_limit / lookback / required_profit) expressed in
our own bar-based units so live and backtest share one predicate.

Wiring:
- ``live_loop`` runs ``DEFAULT_STOPLOSS_GUARD`` always-on.
- ``BacktestConfig.stoploss_guard`` is opt-in (None disables it) so
  every existing sweep/baseline report stays byte-comparable.

Concept port only — no freqtrade code is used (GPL).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class StoplossGuardPolicy:
    # Rolling window in bars of the plan's timeframe (168 x 1h = 7 days).
    lookback_bars: int = 168
    # Losing hard stops inside the window that trip the guard.
    stop_limit: int = 3
    # Only stops whose return_pct is below this count. 0 -> every losing
    # stop (mirrors freqtrade's required_profit default of 0).
    required_profit_pct: Decimal = Decimal("0")


DEFAULT_STOPLOSS_GUARD = StoplossGuardPolicy()


def stoploss_guard_blocks(
    stop_events: Iterable[tuple[int, Decimal]],
    policy: StoplossGuardPolicy = DEFAULT_STOPLOSS_GUARD,
) -> bool:
    """True when >= ``policy.stop_limit`` qualifying stops fall in-window.

    ``stop_events`` yields ``(age_bars, return_pct)`` per closed hard stop,
    where ``age_bars`` is how many bars ago the stop executed (0 = same
    bar). A stop qualifies when its age is within the lookback and its
    return is below ``required_profit_pct``. An empty iterable never trips
    the guard; ``stop_limit <= 0`` disables it.
    """
    if policy.stop_limit <= 0:
        return False
    trips = 0
    for age_bars, return_pct in stop_events:
        if age_bars <= policy.lookback_bars and return_pct < policy.required_profit_pct:
            trips += 1
            if trips >= policy.stop_limit:
                return True
    return False
