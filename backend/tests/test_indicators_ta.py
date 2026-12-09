from decimal import Decimal

import pytest

from app.services import indicators_ta as ita

D = Decimal


def _rising(count: int = 60) -> list[Decimal]:
    return [D(100) + D(i) for i in range(count)]


def _falling(count: int = 60) -> list[Decimal]:
    return [D(100) - D(i) for i in range(count)]


def test_available_and_requires_install() -> None:
    assert ita.available() is True


def test_rsi_bounds_direction() -> None:
    up = ita.rsi(_rising())
    down = ita.rsi(_falling())
    assert D("0") <= down < D("30")
    assert D("70") < up <= D("100")


def test_rsi_insufficient_data_raises() -> None:
    with pytest.raises(ValueError, match="at least"):
        ita.rsi([D(100)] * 5, period=14)


def test_adx_and_directional_indicators() -> None:
    closes = _rising()
    highs = [c + D(1) for c in closes]
    lows = [c - D(1) for c in closes]
    adx = ita.adx(highs, lows, closes)
    plus = ita.plus_di(highs, lows, closes)
    minus = ita.minus_di(highs, lows, closes)
    assert D("0") <= adx <= D("100")
    # steady rise: +DI dominates and ADX is strong
    assert plus > minus
    assert adx > D("25")


def test_bollinger_order() -> None:
    upper, middle, lower = ita.bollinger(_rising())
    assert upper > middle > lower


def test_macd_and_stoch_smoke() -> None:
    closes = _rising()
    highs = [c + D(1) for c in closes]
    lows = [c - D(1) for c in closes]
    macd_line, signal_line, hist = ita.macd(closes)
    assert isinstance(macd_line, Decimal)
    assert isinstance(signal_line, Decimal)
    assert isinstance(hist, Decimal)
    percent_k, percent_d = ita.stoch(highs, lows, closes)
    assert D("0") <= percent_k <= D("100")
    assert D("0") <= percent_d <= D("100")
