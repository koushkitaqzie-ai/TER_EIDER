from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.backtest_engine import (
    BacktestConfig,
    Bar,
    run,
)
from app.services.strategies import MeanReversionZScore, TrendSmaCross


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


def _flash_crash_bars() -> list[Bar]:
    """Decline, then a climb (fast/SMA cross-up entry), then a flash dip.

    The series opens with 10 declining bars so fast SMA starts below slow
    SMA, then climbs +1/bar: TrendSmaCross enters on the cross-up near
    price ~106. Bar 18 is rewritten as a -8% flash close (101) which
    breaches a 3% stop below that entry. After the single-bar dip the
    climb resumes with fast still above slow, so the strategy never emits
    EXIT and un-stopped positions close only at end-of-data.
    """
    start = datetime(2026, 1, 1, tzinfo=UTC)
    prices = [Decimal(110 - index) for index in range(10)]  # 110 .. 101
    price = Decimal(101)
    for _ in range(190):  # bars 10..199: steady climb
        price += Decimal(1)
        prices.append(price)
    prices[18] = Decimal("101")  # flash close: ~-8% vs the 110 pre-flash high
    return [
        Bar(
            ts=start + timedelta(hours=index),
            open=price,
            high=price + Decimal("1"),
            low=price - Decimal("1"),
            close=price,
            volume=Decimal("100"),
        )
        for index, price in enumerate(prices)
    ]


def test_stop_loss_catches_flash_crash() -> None:
    flash = _flash_crash_bars()
    no_stop = run(
        flash,
        TrendSmaCross(fast=5, slow=12),
        BacktestConfig(
            initial_cash=Decimal("10000"),
            fee_bps=Decimal("10"),
            slippage_bps=Decimal("5"),
        ),
    )
    with_stop = run(
        flash,
        TrendSmaCross(fast=5, slow=12),
        BacktestConfig(
            initial_cash=Decimal("10000"),
            fee_bps=Decimal("10"),
            slippage_bps=Decimal("5"),
            stop_loss_pct=Decimal("3"),
        ),
    )

    # Without a stop the position is only closed at end-of-data.
    assert no_stop.trade_count == 1
    assert no_stop.trades[0].exited_at == flash[-1].ts

    # With the 3% stop the flash bar (close 101 <= entry ~106 * 0.97)
    # force-closes that same trade on the flash bar instead of holding it
    # to end-of-data. (TrendSmaCross enters only on a cross-up, and the
    # fast SMA stays above slow after the dip, so no re-entry happens.)
    assert with_stop.trade_count == 1
    stop_trade = with_stop.trades[0]
    assert stop_trade.exited_at == flash[18].ts
    assert stop_trade.exit_price == Decimal("101") * Decimal("0.9995")
    assert stop_trade.bars_held < no_stop.trades[0].bars_held


def _crash_bleed_bars() -> list[Bar]:
    """Stable base, sharp crash, then a slow bleed that never recovers.

    Mean-reversion enters on the crash and — because prices keep drifting
    down — the z-score never climbs back to the exit threshold, so a hard
    stop is the only exit and the signal stays live for re-entries.
    """
    start = datetime(2026, 1, 1, tzinfo=UTC)
    prices = [Decimal("100")] * 40
    price = Decimal("100")
    for _ in range(5):  # crash 100 -> 80
        price -= Decimal("4")
        prices.append(price)
    for _ in range(60):  # bleed ~-0.3/bar
        price -= Decimal("0.3")
        prices.append(price)
    return [
        Bar(
            ts=start + timedelta(hours=index),
            open=price,
            high=price + Decimal("1"),
            low=price - Decimal("1"),
            close=price,
            volume=Decimal("100"),
        )
        for index, price in enumerate(prices)
    ]


def test_stop_cooldown_blocks_churn() -> None:
    crash = _crash_bleed_bars()
    base = dict(
        initial_cash=Decimal("10000"),
        fee_bps=Decimal("10"),
        slippage_bps=Decimal("5"),
        stop_loss_pct=Decimal("3"),
    )
    strategy_params = dict(period=12, enter_z=Decimal("-1.5"), exit_z=Decimal("-0.25"))
    no_cooldown = run(crash, MeanReversionZScore(**strategy_params), BacktestConfig(**base))
    with_cooldown = run(
        crash,
        MeanReversionZScore(**strategy_params),
        BacktestConfig(**base, stop_cooldown_bars=6),
    )

    # The live signal re-enters immediately after every stop without a
    # cooldown (churn); the cooldown version trades strictly fewer times.
    assert no_cooldown.trade_count >= 3
    assert with_cooldown.trade_count < no_cooldown.trade_count
    assert with_cooldown.final_equity > no_cooldown.final_equity
