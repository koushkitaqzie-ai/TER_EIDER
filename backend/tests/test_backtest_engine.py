from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.backtest_engine import (
    BacktestConfig,
    Bar,
    run,
)
from app.services.strategies import TrendSmaCross


def bars(count: int = 200) -> list[Bar]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    output = []
    for index in range(count):
        phase = index % 80
        price = Decimal("100") + Decimal(phase) if phase < 40 else Decimal("180") - Decimal(phase)
        output.append(
            Bar(
                ts=start + timedelta(hours=index),
                open=price,
                high=price + Decimal("1"),
                low=price - Decimal("1"),
                close=price,
                volume=Decimal("100"),
            )
        )
    return output


def test_backtest_runs_without_float() -> None:
    result = run(
        bars(),
        TrendSmaCross(fast=5, slow=12),
        BacktestConfig(
            initial_cash=Decimal("10000"),
            fee_bps=Decimal("10"),
            slippage_bps=Decimal("5"),
        ),
    )
    assert isinstance(result.final_equity, Decimal)
    assert len(result.checksum) == 64
