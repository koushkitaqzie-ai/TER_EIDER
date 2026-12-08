from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any, Protocol

from app.core.constants import Horizon
from app.services import indicators as ind
from app.services.backtest_engine import BarWindow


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


BUILDERS: dict[str, Callable[[dict[str, Any]], Strategy]] = {
    "trend_sma_cross": lambda p: TrendSmaCross(fast=int(p.get("fast", 20)), slow=int(p.get("slow", 50))),
    "mean_reversion_zscore": lambda p: MeanReversionZScore(
        period=int(p.get("period", 30)),
        enter_z=Decimal(str(p.get("enter_z", "-2"))),
        exit_z=Decimal(str(p.get("exit_z", "-0.25"))),
    ),
    "breakout_donchian": lambda p: BreakoutDonchian(
        entry_period=int(p.get("entry_period", 20)), exit_period=int(p.get("exit_period", 10))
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
    ]
