"""TA-Lib-backed indicators behind the project's Decimal interface.

TA-Lib computes in float/numpy internally; every function converts at
the boundary and returns Decimal so callers stay float-free (the
backtest engine's no-float guarantee is untouched — signals are
threshold comparisons on these Decimals).

If the optional `ta-lib` wheel is missing the module still imports and
each function raises a clear error, so the rest of the app keeps working.
"""

from __future__ import annotations

from decimal import Decimal

import numpy as np

try:  # pragma: no cover - exercised by environment, not unit tests
    import talib
except ImportError:  # pragma: no cover
    talib = None  # type: ignore[assignment]

# Enough digits for threshold comparisons without binary noise.
_PLACES = 8


def available() -> bool:
    """True when the ta-lib wheel is importable in this environment."""
    return talib is not None


def _require() -> None:
    if talib is None:
        raise RuntimeError("ta-lib is not installed; install the 'ta-lib' package to use indicators_ta")


def _array(values: list[Decimal]) -> np.ndarray:
    return np.asarray([float(v) for v in values], dtype=float)


def _dec(value: float) -> Decimal:
    if np.isnan(value):
        raise ValueError("ta-lib produced no value for the given data")
    return Decimal(str(round(value, _PLACES)))


def _check_len(name: str, have: int, need: int) -> None:
    if have < need:
        raise ValueError(f"{name} needs at least {need} values, got {have}")


def rsi(closes: list[Decimal], period: int = 14) -> Decimal:
    """Relative Strength Index in [0, 100]."""
    _require()
    _check_len("rsi", len(closes), period + 1)
    out = talib.RSI(_array(closes), timeperiod=period)
    return _dec(float(out[-1]))


def adx(
    highs: list[Decimal],
    lows: list[Decimal],
    closes: list[Decimal],
    period: int = 14,
) -> Decimal:
    """Average Directional Index in [0, 100] (trend strength, no direction)."""
    _require()
    _check_len("adx", len(closes), 2 * period + 1)
    out = talib.ADX(_array(highs), _array(lows), _array(closes), timeperiod=period)
    return _dec(float(out[-1]))


def plus_di(
    highs: list[Decimal],
    lows: list[Decimal],
    closes: list[Decimal],
    period: int = 14,
) -> Decimal:
    """Positive directional indicator (+DI)."""
    _require()
    _check_len("plus_di", len(closes), period + 1)
    out = talib.PLUS_DI(_array(highs), _array(lows), _array(closes), timeperiod=period)
    return _dec(float(out[-1]))


def minus_di(
    highs: list[Decimal],
    lows: list[Decimal],
    closes: list[Decimal],
    period: int = 14,
) -> Decimal:
    """Negative directional indicator (-DI)."""
    _require()
    _check_len("minus_di", len(closes), period + 1)
    out = talib.MINUS_DI(_array(highs), _array(lows), _array(closes), timeperiod=period)
    return _dec(float(out[-1]))


def macd(
    closes: list[Decimal],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> tuple[Decimal, Decimal, Decimal]:
    """MACD (line, signal, histogram)."""
    _require()
    _check_len("macd", len(closes), slow + signal + 1)
    macd_line, signal_line, hist = talib.MACD(
        _array(closes), fastperiod=fast, slowperiod=slow, signalperiod=signal
    )
    return _dec(float(macd_line[-1])), _dec(float(signal_line[-1])), _dec(float(hist[-1]))


def stoch(
    highs: list[Decimal],
    lows: list[Decimal],
    closes: list[Decimal],
    k_period: int = 14,
    d_period: int = 3,
    smooth: int = 3,
) -> tuple[Decimal, Decimal]:
    """Stochastic oscillator (%K, %D)."""
    _require()
    _check_len("stoch", len(closes), k_period + smooth + d_period)
    percent_k, percent_d = talib.STOCH(
        _array(highs),
        _array(lows),
        _array(closes),
        fastk_period=k_period,
        slowk_period=smooth,
        slowk_matype=talib.MA_Type.SMA,
        slowd_period=d_period,
        slowd_matype=talib.MA_Type.SMA,
    )
    return _dec(float(percent_k[-1])), _dec(float(percent_d[-1]))


def bollinger(
    closes: list[Decimal],
    period: int = 20,
    nbdev: float = 2.0,
) -> tuple[Decimal, Decimal, Decimal]:
    """Bollinger Bands (upper, middle, lower)."""
    _require()
    _check_len("bollinger", len(closes), period + 1)
    upper, middle, lower = talib.BBANDS(
        _array(closes), timeperiod=period, nbdevup=nbdev, nbdevdn=nbdev, matype=talib.MA_Type.SMA
    )
    return _dec(float(upper[-1])), _dec(float(middle[-1])), _dec(float(lower[-1]))
