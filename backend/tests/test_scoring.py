from decimal import Decimal

from app.services.scoring import (
    Candidate,
    ScoringPolicy,
    score_candidate,
)


def candidate(**changes) -> Candidate:
    values = {
        "symbol": "BTC/USDT",
        "strategy_code": "trend_sma_cross",
        "strategy_version": "1.0.0",
        "family": "trend",
        "horizon": "mid",
        "timeframe": "1h",
        "regime": "trend_up",
        "trade_count": 50,
        "avg_trade_return_pct": Decimal("1"),
        "avg_bars_held": Decimal("8"),
        "calibration_checksum": "abc",
        "calibration_is_stale": False,
        "realized_vol_bps": Decimal("100"),
        "spread_bps": Decimal("5"),
        "fee_bps": Decimal("10"),
        "slippage_bps": Decimal("5"),
        "stop_distance_bps": Decimal("300"),
    }
    values.update(changes)
    return Candidate(**values)


def test_net_costs_are_subtracted() -> None:
    result = score_candidate(
        candidate(),
        ScoringPolicy(20, Decimal("10")),
    )
    assert result.gross_edge_bps == Decimal("100")
    assert result.total_cost_bps == Decimal("35")
    assert result.net_edge_bps == Decimal("65")
    assert result.accepted


def test_stale_calibration_is_rejected() -> None:
    result = score_candidate(
        candidate(calibration_is_stale=True),
        ScoringPolicy(20, Decimal("10")),
    )
    assert not result.accepted
    assert result.reject_code.value == "stale_calibration"
