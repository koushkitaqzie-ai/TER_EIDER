import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.core.decimals import BPS, HUNDRED, ZERO, quantize_down, to_str
from app.services import positions
from app.services.protections import StoplossGuardPolicy, stoploss_guard_blocks


@dataclass(frozen=True)
class Bar:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


class BarWindow:
    def __init__(self, bars: list[Bar]) -> None:
        if not bars:
            raise ValueError("BarWindow requires bars")
        self._bars = bars
        self._index = 0

    @classmethod
    def at_end(cls, bars: list[Bar]) -> "BarWindow":
        window = cls(bars)
        window._index = len(bars) - 1
        return window

    @property
    def current(self) -> Bar:
        return self._bars[self._index]

    @property
    def index(self) -> int:
        return self._index

    def advance(self) -> bool:
        if self._index + 1 >= len(self._bars):
            return False
        self._index += 1
        return True

    def values(self, field: str, count: int) -> list[Decimal]:
        start = self._index - count + 1
        if start < 0:
            raise ValueError(f"need {count} bars, have {self._index + 1}")
        return [getattr(b, field) for b in self._bars[start : self._index + 1]]

    def closes(self, count: int) -> list[Decimal]:
        return self.values("close", count)

    def highs(self, count: int) -> list[Decimal]:
        return self.values("high", count)

    def lows(self, count: int) -> list[Decimal]:
        return self.values("low", count)


@dataclass(frozen=True)
class BacktestConfig:
    initial_cash: Decimal
    fee_bps: Decimal
    slippage_bps: Decimal
    allocation_pct: Decimal = Decimal("80")
    qty_step: Decimal = Decimal("0.00000001")
    # Hard stop: force an exit on the first bar whose close lands at or
    # below entry_price * (1 - stop_loss_pct/100). None disables it.
    stop_loss_pct: Decimal | None = None
    # Bars to block re-entries after a hard stop fires (0 = re-enter on
    # the next signal). Counters the stop-then-immediately-re-enter churn
    # that a persistent signal condition would otherwise cause.
    stop_cooldown_bars: int = 0
    # Freqtrade-style trailing stop (concept only): once armed, the hard
    # stop ratchets to stop_loss_pct below the highest close since entry.
    # Activation: unrealized peak gain must reach trailing_activation_pct
    # (None = 0 -> trail from the first bar). False keeps the fixed
    # entry-based stop (live default today).
    trailing_stop: bool = False
    trailing_activation_pct: Decimal | None = None
    # Fixed take-profit: force an exit at the first close at or above
    # entry * (1 + take_profit_pct/100). None disables it.
    take_profit_pct: Decimal | None = None
    # Loss-streak entry guard (StoplossGuard concept): block re-entries
    # while >= stop_limit losing hard stops closed within lookback_bars.
    # None disables it — the default keeps every existing sweep/baseline
    # report comparable; live runs the same policy always-on.
    stoploss_guard: StoplossGuardPolicy | None = None


@dataclass(frozen=True)
class Trade:
    entered_at: datetime
    exited_at: datetime
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    fee_paid: Decimal
    return_pct: Decimal
    bars_held: int
    # Why the position closed: "signal" (strategy EXIT / end of data),
    # "stop_loss" (hard or trailing stop), "take_profit" (fixed TP).
    # Default keeps existing constructors working.
    exit_reason: str = "signal"

    def as_dict(self) -> dict:
        return {
            "entered_at": self.entered_at.isoformat(),
            "exited_at": self.exited_at.isoformat(),
            "quantity": to_str(self.quantity),
            "entry_price": to_str(self.entry_price),
            "exit_price": to_str(self.exit_price),
            "fee_paid": to_str(self.fee_paid),
            "return_pct": to_str(self.return_pct),
            "bars_held": self.bars_held,
            "exit_reason": self.exit_reason,
        }


@dataclass(frozen=True)
class BacktestResult:
    final_equity: Decimal
    trade_count: int
    win_rate_pct: Decimal
    avg_trade_return_pct: Decimal
    avg_bars_held: Decimal
    max_drawdown_pct: Decimal
    trades: tuple[Trade, ...]
    checksum: str

    def metrics(self) -> dict:
        return {
            "final_equity": to_str(self.final_equity),
            "trade_count": self.trade_count,
            "win_rate_pct": to_str(self.win_rate_pct),
            "avg_trade_return_pct": to_str(self.avg_trade_return_pct),
            "avg_bars_held": to_str(self.avg_bars_held),
            "max_drawdown_pct": to_str(self.max_drawdown_pct),
        }


def _buy_price(close: Decimal, slippage_bps: Decimal) -> Decimal:
    return close * (Decimal("1") + slippage_bps / BPS)


def _sell_price(close: Decimal, slippage_bps: Decimal) -> Decimal:
    return close * (Decimal("1") - slippage_bps / BPS)


def _close_position(
    *,
    cash: Decimal,
    quantity: Decimal,
    entry_price: Decimal,
    entry_fee: Decimal,
    entered_at: datetime | None,
    exited_at: datetime,
    exit_price: Decimal,
    fee_bps: Decimal,
    bars_held: int,
    exit_reason: str = "signal",
) -> tuple[Decimal, "Trade"]:
    """Settle an open long at `exit_price` and return (cash_after, trade)."""
    gross = quantity * exit_price
    exit_fee = gross * fee_bps / BPS
    total_cost = quantity * entry_price + entry_fee
    proceeds = gross - exit_fee
    return_pct = (proceeds - total_cost) / total_cost * HUNDRED
    trade = Trade(
        entered_at=entered_at or exited_at,
        exited_at=exited_at,
        quantity=quantity,
        entry_price=entry_price,
        exit_price=exit_price,
        fee_paid=entry_fee + exit_fee,
        return_pct=return_pct,
        bars_held=bars_held,
        exit_reason=exit_reason,
    )
    return cash + gross - exit_fee, trade


def run(bars: list[Bar], strategy, config: BacktestConfig) -> BacktestResult:
    if len(bars) < strategy.warmup():
        raise ValueError("insufficient bars")
    if config.initial_cash <= ZERO:
        raise ValueError("initial cash must be positive")

    from app.services.strategies import Signal

    cash = config.initial_cash
    quantity = ZERO
    entry_price = ZERO
    entry_fee = ZERO
    entry_index = 0
    entered_at: datetime | None = None
    no_entry_before = 0  # bar index gate set by a hard-stop cooldown
    price_peak = ZERO  # highest close since entry (trailing-stop high-water)
    trades: list[Trade] = []
    # (exit bar index, return_pct) per closed hard stop — feeds the
    # loss-streak entry guard when one is configured.
    stop_exits: list[tuple[int, Decimal]] = []
    peak = cash
    max_drawdown = ZERO
    window = BarWindow(bars)
    for _ in range(strategy.warmup() - 1):
        window.advance()

    while True:
        bar = window.current
        guard_policy = config.stoploss_guard
        guard_on = guard_policy is not None and stoploss_guard_blocks(
            ((window.index - idx, ret) for idx, ret in stop_exits),
            guard_policy,
        )
        signal = strategy.decide(window, quantity > ZERO)

        stop_level = None
        tp_level = None
        if quantity > ZERO:
            price_peak = max(price_peak, bar.close)
            if config.stop_loss_pct is not None:
                activation = config.trailing_activation_pct or ZERO
                armed = config.trailing_stop and price_peak >= entry_price * (
                    Decimal("1") + activation / HUNDRED
                )
                stop_level = positions.stop_level(
                    entry_price,
                    config.stop_loss_pct,
                    peak=price_peak,
                    trailing_active=armed,
                )
            if config.take_profit_pct is not None and config.take_profit_pct > ZERO:
                tp_level = entry_price * (Decimal("1") + config.take_profit_pct / HUNDRED)

        if stop_level is not None and bar.close <= stop_level:
            # Hard stop: close-based exit at the first bar that breaches
            # the stop level (entry-based, or peak-based once trailing is
            # armed), regardless of what the strategy says.
            cash, stop_trade = _close_position(
                cash=cash,
                quantity=quantity,
                entry_price=entry_price,
                entry_fee=entry_fee,
                entered_at=entered_at,
                exited_at=bar.ts,
                exit_price=_sell_price(bar.close, config.slippage_bps),
                fee_bps=config.fee_bps,
                bars_held=window.index - entry_index,
                exit_reason="stop_loss",
            )
            trades.append(stop_trade)
            stop_exits.append((window.index, stop_trade.return_pct))
            quantity = ZERO
            no_entry_before = window.index + config.stop_cooldown_bars

        elif tp_level is not None and bar.close >= tp_level:
            # Fixed take-profit: lock the winner at the configured gain
            # (freqtrade minimal_roi concept). No re-entry cooldown - the
            # stop cooldown exists to break stop->re-enter churn only.
            cash, tp_trade = _close_position(
                cash=cash,
                quantity=quantity,
                entry_price=entry_price,
                entry_fee=entry_fee,
                entered_at=entered_at,
                exited_at=bar.ts,
                exit_price=_sell_price(bar.close, config.slippage_bps),
                fee_bps=config.fee_bps,
                bars_held=window.index - entry_index,
                exit_reason="take_profit",
            )
            trades.append(tp_trade)
            quantity = ZERO

        elif (
            signal is Signal.ENTER_LONG
            and quantity == ZERO
            and window.index >= no_entry_before
            and not guard_on
        ):
            price = _buy_price(bar.close, config.slippage_bps)
            budget = cash * config.allocation_pct / HUNDRED
            fee_rate = config.fee_bps / BPS
            quantity = quantize_down(budget / (price * (Decimal("1") + fee_rate)), config.qty_step)
            gross = quantity * price
            fee = gross * fee_rate
            if quantity > ZERO and gross + fee <= cash:
                cash -= gross + fee
                entry_price, entry_fee = price, fee
                entry_index, entered_at = window.index, bar.ts
                price_peak = bar.close
            else:
                quantity = ZERO

        elif signal is Signal.EXIT and quantity > ZERO:
            cash, exit_trade = _close_position(
                cash=cash,
                quantity=quantity,
                entry_price=entry_price,
                entry_fee=entry_fee,
                entered_at=entered_at,
                exited_at=bar.ts,
                exit_price=_sell_price(bar.close, config.slippage_bps),
                fee_bps=config.fee_bps,
                bars_held=window.index - entry_index,
            )
            trades.append(exit_trade)
            quantity = ZERO

        equity = cash + quantity * bar.close
        peak = max(peak, equity)
        if peak > ZERO:
            max_drawdown = max(max_drawdown, (peak - equity) / peak * HUNDRED)
        if not window.advance():
            break

    if quantity > ZERO:
        bar = bars[-1]
        cash, final_trade = _close_position(
            cash=cash,
            quantity=quantity,
            entry_price=entry_price,
            entry_fee=entry_fee,
            entered_at=entered_at,
            exited_at=bar.ts,
            exit_price=_sell_price(bar.close, config.slippage_bps),
            fee_bps=config.fee_bps,
            bars_held=len(bars) - 1 - entry_index,
        )
        trades.append(final_trade)

    count = len(trades)
    wins = sum(1 for t in trades if t.return_pct > ZERO)
    avg_return = sum((t.return_pct for t in trades), ZERO) / Decimal(count) if count else ZERO
    avg_bars = Decimal(sum(t.bars_held for t in trades)) / Decimal(count) if count else ZERO
    win_rate = Decimal(wins) / Decimal(count) * HUNDRED if count else ZERO
    payload = {
        "final_equity": to_str(cash),
        "trades": [t.as_dict() for t in trades],
        "max_drawdown_pct": to_str(max_drawdown),
    }
    checksum = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return BacktestResult(cash, count, win_rate, avg_return, avg_bars, max_drawdown, tuple(trades), checksum)
