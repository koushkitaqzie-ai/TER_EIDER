from decimal import Decimal

from app.services.backtest_engine import (
    BacktestConfig,
    run,
)
from app.services.strategies import TrendSmaCross
from tests.test_backtest_engine import bars


def test_identical_input_is_bit_identical() -> None:
    config = BacktestConfig(
        initial_cash=Decimal("10000"),
        fee_bps=Decimal("10"),
        slippage_bps=Decimal("5"),
    )
    first = run(
        bars(),
        TrendSmaCross(fast=5, slow=12),
        config,
    )
    second = run(
        bars(),
        TrendSmaCross(fast=5, slow=12),
        config,
    )
    assert first == second
    assert first.checksum == second.checksum
