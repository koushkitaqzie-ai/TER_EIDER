from app.core.constants import Family

FAMILIES = {
    "trend_sma_cross": Family.TREND,
    "mean_reversion_zscore": Family.MEAN_REVERSION,
    "breakout_donchian": Family.BREAKOUT,
    "rsi_pullback": Family.MOMENTUM,
}


def family_of(strategy_code: str) -> str:
    try:
        return FAMILIES[strategy_code].value
    except KeyError as exc:
        raise ValueError(f"strategy family is not registered: {strategy_code}") from exc
