from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, Protocol

from app.core.constants import REGIME_LOOKBACK_BARS, Horizon, Regime
from app.services import indicators as ind
from app.services import indicators_ta as ind_ta
from app.services.backtest_engine import BarWindow
from app.services.calibration import family_of
from app.services.regime import RegimeDetector


class Signal(str, Enum):
    ENTER_LONG = "enter_long"
    EXIT = "exit"
    HOLD = "hold"


class Strategy(Protocol):
    @property
    def code(self) -> str: ...
    @property
    def version(self) -> str: ...
    @property
    def horizon(self) -> str: ...

    def warmup(self) -> int: ...
    def decide(self, window: BarWindow, in_position: bool) -> Signal: ...


# Which market regimes each strategy family may open positions in.
# Exits are never gated — a flat regime flip must always be able to
# close a position. The sweep runs gate on/off so the data picks.
_ENTRY_REGIMES: dict[str, frozenset[Regime]] = {
    "mean_reversion": frozenset({Regime.RANGE, Regime.TREND_UP}),
    "trend": frozenset({Regime.TREND_UP}),
    "breakout": frozenset({Regime.TREND_UP}),
    "momentum": frozenset({Regime.TREND_UP}),
}


class RegimeGated:
    """Blocks ENTER signals when the current regime is hostile to the
    strategy family; exits always pass through to the wrapped strategy.

    Activated per-leg via the `regime_gate` param (bool-ish), so no new
    strategy code or plan migration is needed.
    """

    def __init__(self, inner: Strategy, family: str) -> None:
        self.inner = inner
        self.family = family

    @property
    def code(self) -> str:
        return self.inner.code

    @property
    def version(self) -> str:
        return self.inner.version

    @property
    def horizon(self) -> str:
        return self.inner.horizon

    def warmup(self) -> int:
        return max(self.inner.warmup(), REGIME_LOOKBACK_BARS)

    def decide(self, window: BarWindow, in_position: bool) -> Signal:
        if in_position:
            return self.inner.decide(window, in_position)
        state = RegimeDetector().replay(window.closes(REGIME_LOOKBACK_BARS))
        if state.regime not in _ENTRY_REGIMES.get(self.family, frozenset()):
            return Signal.HOLD
        return self.inner.decide(window, in_position)


@dataclass(frozen=True)
class TrendSmaCross:
    fast: int = 20
    slow: int = 50
    code: str = "trend_sma_cross"
    version: str = "1.0.0"
    horizon: str = Horizon.MID.value

    def __post_init__(self) -> None:
        if self.fast < 2 or self.slow <= self.fast:
            raise ValueError("require 2 <= fast < slow")

    def warmup(self) -> int:
        return self.slow + 1

    def decide(self, window: BarWindow, in_position: bool) -> Signal:
        closes = window.closes(self.slow + 1)
        fast_now = ind.sma(closes, self.fast)
        slow_now = ind.sma(closes, self.slow)
        fast_prev = ind.sma(closes[:-1], self.fast)
        slow_prev = ind.sma(closes[:-1], self.slow)
        if not in_position and fast_prev <= slow_prev and fast_now > slow_now:
            return Signal.ENTER_LONG
        if in_position and fast_prev >= slow_prev and fast_now < slow_now:
            return Signal.EXIT
        return Signal.HOLD


@dataclass(frozen=True)
class MeanReversionZScore:
    period: int = 30
    enter_z: Decimal = Decimal("-2")
    exit_z: Decimal = Decimal("-0.25")
    code: str = "mean_reversion_zscore"
    version: str = "1.0.0"
    horizon: str = Horizon.SHORT.value

    def __post_init__(self) -> None:
        if self.period < 5 or self.enter_z >= self.exit_z:
            raise ValueError("invalid z-score parameters")

    def warmup(self) -> int:
        return self.period

    def decide(self, window: BarWindow, in_position: bool) -> Signal:
        z = ind.zscore(window.closes(self.period), self.period)
        if not in_position and z <= self.enter_z:
            return Signal.ENTER_LONG
        if in_position and z >= self.exit_z:
            return Signal.EXIT
        return Signal.HOLD


@dataclass(frozen=True)
class BreakoutDonchian:
    entry_period: int = 20
    exit_period: int = 10
    code: str = "breakout_donchian"
    version: str = "1.0.0"
    horizon: str = Horizon.MID.value

    def __post_init__(self) -> None:
        if self.entry_period < 2 or self.exit_period < 2:
            raise ValueError("Donchian periods must be >= 2")

    def warmup(self) -> int:
        return max(self.entry_period, self.exit_period) + 1

    def decide(self, window: BarWindow, in_position: bool) -> Signal:
        closes = window.closes(self.warmup())
        current = closes[-1]
        if not in_position and current > ind.highest(closes, self.entry_period, exclude_last=True):
            return Signal.ENTER_LONG
        if in_position and current < ind.lowest(closes, self.exit_period, exclude_last=True):
            return Signal.EXIT
        return Signal.HOLD


@dataclass(frozen=True)
class RsiPullback:
    """Momentum pullback: buy RSI dips while +DI/-DI say the trend is up
    and ADX says it is strong; exit when RSI stretches or the directional
    trend flips (TA-Lib-backed, see app.services.indicators_ta)."""

    rsi_period: int = 7
    adx_period: int = 14
    buy_level: Decimal = Decimal("35")
    sell_level: Decimal = Decimal("70")
    adx_min: Decimal = Decimal("25")
    code: str = "rsi_pullback"
    version: str = "1.0.0"
    horizon: str = Horizon.MID.value

    def __post_init__(self) -> None:
        if self.rsi_period < 2 or self.adx_period < 2:
            raise ValueError("periods must be >= 2")
        if self.buy_level >= self.sell_level:
            raise ValueError("require buy_level < sell_level")
        if self.adx_min <= 0:
            raise ValueError("adx_min must be positive")

    def warmup(self) -> int:
        return max(self.rsi_period + 1, 2 * self.adx_period + 1)

    def decide(self, window: BarWindow, in_position: bool) -> Signal:
        need = self.warmup()
        closes = window.closes(need)
        highs = window.highs(need)
        lows = window.lows(need)
        try:
            rsi_value = ind_ta.rsi(closes, self.rsi_period)
            adx_value = ind_ta.adx(highs, lows, closes, self.adx_period)
            plus = ind_ta.plus_di(highs, lows, closes, self.adx_period)
            minus = ind_ta.minus_di(highs, lows, closes, self.adx_period)
        except ValueError:
            # Degenerate window (e.g. constant prices -> undefined RSI):
            # never trade on an undefined reading.
            return Signal.HOLD
        if not in_position:
            if plus > minus and adx_value >= self.adx_min and rsi_value <= self.buy_level:
                return Signal.ENTER_LONG
            return Signal.HOLD
        if rsi_value >= self.sell_level or minus > plus:
            return Signal.EXIT
        return Signal.HOLD


def _gate(strategy: Strategy, params: dict[str, Any]) -> Strategy:
    """Wrap with the regime gate when the leg asks for it."""
    flag = params.get("regime_gate", False)
    if flag is True or str(flag).lower() in {"1", "true", "yes"}:
        return RegimeGated(strategy, family_of(strategy.code))
    return strategy


BUILDERS: dict[str, Callable[[dict[str, Any]], Strategy]] = {
    "trend_sma_cross": lambda p: _gate(
        TrendSmaCross(fast=int(p.get("fast", 20)), slow=int(p.get("slow", 50))), p
    ),
    "mean_reversion_zscore": lambda p: _gate(
        MeanReversionZScore(
            period=int(p.get("period", 30)),
            enter_z=Decimal(str(p.get("enter_z", "-2"))),
            exit_z=Decimal(str(p.get("exit_z", "-0.25"))),
        ),
        p,
    ),
    "breakout_donchian": lambda p: _gate(
        BreakoutDonchian(
            entry_period=int(p.get("entry_period", 20)), exit_period=int(p.get("exit_period", 10))
        ),
        p,
    ),
    "rsi_pullback": lambda p: _gate(
        RsiPullback(
            rsi_period=int(p.get("rsi_period", 7)),
            adx_period=int(p.get("adx_period", 14)),
            buy_level=Decimal(str(p.get("buy_level", "35"))),
            sell_level=Decimal(str(p.get("sell_level", "70"))),
            adx_min=Decimal(str(p.get("adx_min", "25"))),
        ),
        p,
    ),
}


def build(code: str, version: str, params: dict) -> Strategy:
    if version != "1.0.0":
        raise ValueError(f"unsupported strategy version: {version}")
    try:
        return BUILDERS[code](params)
    except KeyError as exc:
        raise ValueError(f"unknown strategy: {code}") from exc


def catalogue() -> list[dict]:
    return [
        {
            "code": "trend_sma_cross",
            "version": "1.0.0",
            "horizon": "mid",
            "defaults": {"fast": 20, "slow": 50},
        },
        {
            "code": "mean_reversion_zscore",
            "version": "1.0.0",
            "horizon": "short",
            "defaults": {"period": 30, "enter_z": "-2", "exit_z": "-0.25"},
        },
        {
            "code": "breakout_donchian",
            "version": "1.0.0",
            "horizon": "mid",
            "defaults": {"entry_period": 20, "exit_period": 10},
        },
        {
            "code": "rsi_pullback",
            "version": "1.0.0",
            "horizon": "mid",
            "defaults": {
                "rsi_period": 7,
                "adx_period": 14,
                "buy_level": "35",
                "sell_level": "70",
                "adx_min": "25",
            },
        },
    ]
