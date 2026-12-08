from dataclasses import dataclass
from decimal import Decimal

from app.core.constants import Regime
from app.services import indicators as ind


@dataclass(frozen=True)
class RegimeState:
    regime: Regime
    trend_pct: Decimal
    volatility_bps: Decimal


class RegimeDetector:
    def __init__(
        self,
        fast: int = 50,
        slow: int = 200,
        trend_threshold_pct: Decimal = Decimal("2"),
        high_vol_bps: Decimal = Decimal("250"),
    ) -> None:
        self.fast = fast
        self.slow = slow
        self.trend_threshold_pct = trend_threshold_pct
        self.high_vol_bps = high_vol_bps

    def replay(self, closes: list[Decimal]) -> RegimeState:
        if len(closes) < self.slow:
            raise ValueError(f"regime needs {self.slow} closes")
        fast = ind.sma(closes, self.fast)
        slow = ind.sma(closes, self.slow)
        trend = (fast - slow) / slow * Decimal("100") if slow else Decimal("0")
        vol = ind.realized_vol_bps(closes[-61:])
        if vol >= self.high_vol_bps:
            regime = Regime.HIGH_VOL
        elif trend >= self.trend_threshold_pct:
            regime = Regime.TREND_UP
        elif trend <= -self.trend_threshold_pct:
            regime = Regime.TREND_DOWN
        else:
            regime = Regime.RANGE
        return RegimeState(regime, trend, vol)
