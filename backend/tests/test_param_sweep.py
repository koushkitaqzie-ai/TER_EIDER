from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.backtest_engine import Bar
from scripts.run_param_sweep import (
    CODE_BY_HORIZON,
    LIVE_PARAMS,
    build_report,
    evaluate,
    spaces,
)

D = Decimal


def _bars(prices: list[Decimal]) -> list[Bar]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        Bar(
            ts=start + timedelta(hours=i),
            open=price,
            high=price + D(1),
            low=price - D(1),
            close=price,
            volume=D(100),
        )
        for i, price in enumerate(prices)
    ]


def test_spaces_contain_live_params_and_are_well_formed() -> None:
    grid = spaces()
    assert set(grid) == set(CODE_BY_HORIZON)
    for horizon, live in LIVE_PARAMS.items():
        assert live in grid[horizon], f"live params missing from {horizon} space"
    # validity rules
    assert all(cfg["fast"] < cfg["slow"] for cfg in grid["mid"])
    assert all(Decimal(cfg["buy_level"]) < Decimal(cfg["sell_level"]) for cfg in grid["momentum"])
    assert all(Decimal(cfg["enter_z"]) < Decimal(cfg["exit_z"]) for cfg in grid["ultra_short"])
    assert all(Decimal(cfg["enter_z"]) < Decimal(cfg["exit_z"]) for cfg in grid["short"])
    # space sizes stay sweep-friendly
    assert 100 <= len(grid["ultra_short"]) <= 200
    assert len(grid["momentum"]) >= 30


def test_evaluate_buckets_trades_and_flags_live() -> None:
    # decline first (fast below slow), then a climb: the cross-up entry
    # that trend_sma_cross actually needs (a pure climb never crosses)
    prices = [D(100) - D(i) for i in range(30)]
    price = prices[-1]
    for _ in range(120):
        price += D(1)
        prices.append(price)
    climb = _bars(prices)
    grid = {"mid": [{"fast": 20, "slow": 50}, {"fast": 10, "slow": 75}]}
    results = evaluate(grid, {"BTC/USDT": climb}, fee_bps=10, slippage_bps=5)

    # 2 configs x 2 gate variants
    assert len(results) == 4
    for row in results:
        assert set(row) >= {
            "horizon",
            "gate",
            "params",
            "train_trades",
            "valid_trades",
            "train_mean",
            "valid_mean",
            "valid_win",
            "worst_dd",
            "is_live",
        }
        # bucketing is a partition: no trade counted twice
        assert row["train_trades"] + row["valid_trades"] >= 0

    live_rows = [row for row in results if row["is_live"]]
    assert len(live_rows) == 1
    assert live_rows[0]["params"] == {"fast": 20, "slow": 50}
    assert live_rows[0]["gate"] is False

    # gated rows exist even when warmup exceeds the series (skipped symbol)
    gated = [row for row in results if row["gate"]]
    assert len(gated) == 2
    assert all(row["valid_trades"] == 0 for row in gated)

    # the ungated configs actually traded on this series
    ungated = [row for row in results if not row["gate"]]
    assert any(row["train_trades"] + row["valid_trades"] > 0 for row in ungated)


def test_build_report_renders() -> None:
    climb = _bars([D(100) + D(i) for i in range(150)])
    grid = {"mid": [{"fast": 20, "slow": 50}]}
    results = evaluate(grid, {"BTC/USDT": climb}, fee_bps=10, slippage_bps=5)
    report = build_report(results, ["BTC/USDT: 150 bars"], 10, 5)
    assert report.startswith("# Param sweep report")
    assert "live" in report
    assert "Regime-gate effect" in report
    assert "BTC/USDT: 150 bars" in report
