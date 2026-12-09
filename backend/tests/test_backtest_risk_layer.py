"""Risk-layer exits in the backtest engine: trailing stop + take-profit.

Uses a buy-and-hold stub strategy so the assertions isolate the risk
layer (a real strategy's own EXIT signal would confound the exits).
Zero fee/slippage keeps the price math exact.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.backtest_engine import BacktestConfig, Bar, run
from app.services.strategies import Signal

D = Decimal


class _BuyHold:
    """ENTER once, then HOLD forever - only the risk layer can exit."""

    def warmup(self) -> int:
        return 1

    def decide(self, window, in_position: bool) -> Signal:
        return Signal.HOLD if in_position else Signal.ENTER_LONG


def _path(prices: list[Decimal]) -> list[Bar]:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        Bar(
            ts=start + timedelta(hours=index),
            open=price,
            high=price,
            low=price,
            close=price,
            volume=D("100"),
        )
        for index, price in enumerate(prices)
    ]


def _rally_then_retrace() -> list[Decimal]:
    """Flat 100, climb to 130, retrace to 90 (base stop sits at 97)."""
    prices = [D("100")] * 5
    price = D("100")
    for _ in range(30):
        price += D("1")
        prices.append(price)
    for _ in range(40):
        price -= D("1")
        prices.append(price)
    return prices


def _config(**overrides) -> BacktestConfig:
    base = dict(
        initial_cash=D("10000"),
        fee_bps=D("0"),
        slippage_bps=D("0"),
        stop_loss_pct=D("3"),
    )
    base.update(overrides)
    return BacktestConfig(**base)


def test_trailing_stop_locks_gain_vs_fixed_stop() -> None:
    bars = _path(_rally_then_retrace())
    trailing = run(bars, _BuyHold(), _config(trailing_stop=True))
    fixed = run(bars, _BuyHold(), _config())

    assert trailing.trades and fixed.trades
    t_trade, f_trade = trailing.trades[0], fixed.trades[0]
    # peak 130 -> trail level 126.1: exits in profit, well before the
    # fixed stop (97) which only fires deep in the retrace.
    assert t_trade.return_pct > D("20")
    assert f_trade.return_pct < D("0")
    assert t_trade.bars_held < f_trade.bars_held
    assert t_trade.exit_price > f_trade.exit_price


def test_take_profit_exits_at_target() -> None:
    prices = [D("100")] * 5
    price = D("100")
    for _ in range(20):
        price += D("1")
        prices.append(price)
    prices += [D("120")] * 10
    bars = _path(prices)

    with_tp = run(bars, _BuyHold(), _config(take_profit_pct=D("10")))
    without_tp = run(bars, _BuyHold(), _config())

    # first close at/above entry * 1.10 = 110 -> locked ~+10%. The stub
    # re-enters afterwards (no TP cooldown by design), so count >= 1.
    assert with_tp.trades
    tp_trade = with_tp.trades[0]
    assert tp_trade.exit_price == D("110")
    assert tp_trade.return_pct > D("9")
    assert tp_trade.bars_held < without_tp.trades[0].bars_held
    # without the take-profit the winner rides to the end of the data
    assert len(without_tp.trades) == 1
    assert without_tp.trades[0].exit_price == D("120")


def test_trailing_activation_gates_the_ratchet() -> None:
    bars = _path(_rally_then_retrace())
    # 50% activation is unreachable (peak gain is 30%): behaves like the
    # fixed entry stop - no ratcheted exit in profit.
    gated = run(bars, _BuyHold(), _config(trailing_stop=True, trailing_activation_pct=D("50")))
    trailing = run(bars, _BuyHold(), _config(trailing_stop=True))

    assert gated.trades and trailing.trades
    assert gated.trades[0].exit_price < D("110")  # never trailed in profit
    assert gated.trades[0].return_pct < trailing.trades[0].return_pct
