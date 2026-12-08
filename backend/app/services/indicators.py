from decimal import Decimal

from app.core.decimals import BPS, CTX, ZERO, ln, sqrt


def mean(values: list[Decimal]) -> Decimal:
    if not values:
        raise ValueError("mean requires at least one value")
    return sum(values, ZERO) / Decimal(len(values))


def sma(values: list[Decimal], period: int) -> Decimal:
    if period <= 0 or len(values) < period:
        raise ValueError("insufficient values for SMA")
    return mean(values[-period:])


def variance(values: list[Decimal], sample: bool = True) -> Decimal:
    if len(values) < (2 if sample else 1):
        return ZERO
    m = mean(values)
    denominator = len(values) - 1 if sample else len(values)
    with __import__("decimal").localcontext(CTX):
        return sum(((x - m) ** 2 for x in values), ZERO) / Decimal(denominator)


def stddev(values: list[Decimal], sample: bool = True) -> Decimal:
    return sqrt(variance(values, sample=sample))


def zscore(values: list[Decimal], period: int) -> Decimal:
    window = values[-period:]
    if len(window) < period:
        raise ValueError("insufficient values for z-score")
    sigma = stddev(window)
    return ZERO if sigma == ZERO else (window[-1] - mean(window)) / sigma


def highest(values: list[Decimal], period: int, exclude_last: bool = False) -> Decimal:
    source = values[:-1] if exclude_last else values
    if len(source) < period:
        raise ValueError("insufficient values for highest")
    return max(source[-period:])


def lowest(values: list[Decimal], period: int, exclude_last: bool = False) -> Decimal:
    source = values[:-1] if exclude_last else values
    if len(source) < period:
        raise ValueError("insufficient values for lowest")
    return min(source[-period:])


def log_returns(closes: list[Decimal]) -> list[Decimal]:
    if len(closes) < 2:
        return []
    return [ln(closes[i] / closes[i - 1]) for i in range(1, len(closes))]


def correlation(a: list[Decimal], b: list[Decimal]) -> Decimal:
    n = min(len(a), len(b))
    if n < 2:
        return ZERO
    x, y = a[-n:], b[-n:]
    mx, my = mean(x), mean(y)
    covariance = sum(((x[i] - mx) * (y[i] - my) for i in range(n)), ZERO)
    sx = sqrt(sum(((v - mx) ** 2 for v in x), ZERO))
    sy = sqrt(sum(((v - my) ** 2 for v in y), ZERO))
    return ZERO if sx == ZERO or sy == ZERO else covariance / (sx * sy)


def realized_vol_bps(closes: list[Decimal]) -> Decimal:
    returns = log_returns(closes)
    return stddev(returns) * BPS if len(returns) >= 2 else ZERO


def true_ranges(highs: list[Decimal], lows: list[Decimal], closes: list[Decimal]) -> list[Decimal]:
    n = min(len(highs), len(lows), len(closes))
    if n < 2:
        return []
    out: list[Decimal] = []
    for i in range(1, n):
        out.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    return out


def atr(highs: list[Decimal], lows: list[Decimal], closes: list[Decimal], period: int) -> Decimal:
    ranges = true_ranges(highs, lows, closes)
    return sma(ranges, period)


def pct_change(old: Decimal, new: Decimal) -> Decimal:
    return ZERO if old == ZERO else (new - old) / old * Decimal("100")


def drawdown_pct(peak: Decimal, current: Decimal) -> Decimal:
    return ZERO if peak <= ZERO else max((peak - current) / peak * Decimal("100"), ZERO)
