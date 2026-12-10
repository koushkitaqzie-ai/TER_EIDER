"""Open-position average entry prices and hard-stop checks (paper).

The paper stack keeps only wallet quantities — no cost basis — so the
stop-loss enforcement in `live_loop` derives the average entry price of
each open long from the fill history (average-cost method, fees
included, mirroring the realized-PnL math in `app/bot/reporter.py`).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import OrderSide
from app.core.decimals import ZERO
from app.models.simulation import Fill, Instrument, Order

# (symbol, side, quantity, price, fee_quantity) for one paper fill.
FillRow = tuple[str, str, Decimal, Decimal, Decimal]


def average_entries(rows: list[FillRow]) -> dict[str, Decimal]:
    """Average entry price per symbol for the currently open long inventory.

    BUY  -> accumulate quantity and cost (notional + fee).
    SELL -> reduce quantity at the running average (average-cost method);
            a flat symbol is dropped from the result.
    """
    qty_by_symbol: dict[str, Decimal] = {}
    cost_by_symbol: dict[str, Decimal] = {}
    for symbol, side, qty, price, fee in rows:
        current_qty = qty_by_symbol.get(symbol, ZERO)
        current_cost = cost_by_symbol.get(symbol, ZERO)
        if side == OrderSide.BUY.value:
            qty_by_symbol[symbol] = current_qty + qty
            cost_by_symbol[symbol] = current_cost + qty * price + fee
        elif current_qty > ZERO:
            remaining = max(current_qty - qty, ZERO)
            avg = current_cost / current_qty
            qty_by_symbol[symbol] = remaining
            cost_by_symbol[symbol] = avg * remaining if remaining > ZERO else ZERO
    return {
        symbol: cost_by_symbol[symbol] / qty
        for symbol, qty in qty_by_symbol.items()
        if qty > ZERO and cost_by_symbol[symbol] > ZERO
    }


async def open_avg_entries(session: AsyncSession, account_id: UUID) -> dict[str, Decimal]:
    """Average entry price per symbol for the account's open paper longs."""
    stmt = (
        select(Instrument.symbol, Order.side, Fill.quantity, Fill.price, Fill.fee_quantity)
        .join(Order, Order.id == Fill.order_id)
        .join(Instrument, Instrument.id == Order.instrument_id)
        .where(Order.account_id == account_id)
        .order_by(Fill.filled_at.asc(), Fill.id.asc())
    )
    rows: list[FillRow] = [
        (symbol, side, quantity, price, fee)
        for symbol, side, quantity, price, fee in (await session.execute(stmt)).all()
    ]
    return average_entries(rows)


def stop_level(
    avg_entry: Decimal,
    stop_loss_pct: Decimal,
    peak: Decimal | None = None,
    trailing_active: bool = False,
) -> Decimal | None:
    """Hard-stop price level below the average entry.

    Base level is entry-based (`avg_entry * (1 - stop_loss_pct/100)`).
    When `trailing_active` (freqtrade-style trailing: armed and a `peak`
    high-water close is known), the level ratchets up to the same stop
    distance below the peak — never below the base level, never down.
    `None` disables the stop (same contract as before).
    """
    if avg_entry <= ZERO or stop_loss_pct <= ZERO:
        return None
    base = avg_entry * (Decimal("1") - stop_loss_pct / Decimal("100"))
    if trailing_active and peak is not None and peak > avg_entry:
        trail = peak * (Decimal("1") - stop_loss_pct / Decimal("100"))
        return max(base, trail)
    return base


async def open_entry_info(session: AsyncSession, account_id: UUID) -> dict[str, tuple[datetime, UUID | None]]:
    """Latest BUY fill per symbol for open longs: `(filled_at, plan_id)`.

    `filled_at` bounds the trailing-stop high-water window (only closes at or
    after the entry fill may ratchet the peak) and feeds the entry-bar exit
    guard; `plan_id` is the attribution stamped on the entry order (None for
    legacy rows) so run_cycle knows WHICH plan owns the position.
    """
    stmt = (
        select(Instrument.symbol, Fill.filled_at, Order.plan_id)
        .join(Order, Order.id == Fill.order_id)
        .join(Instrument, Instrument.id == Order.instrument_id)
        .where(Order.account_id == account_id, Order.side == OrderSide.BUY.value)
        .order_by(Instrument.symbol, Fill.filled_at.desc())
    )
    info: dict[str, tuple[datetime, UUID | None]] = {}
    for symbol, filled_at, plan_id in (await session.execute(stmt)).all():
        if symbol not in info:
            info[symbol] = (filled_at, plan_id)
    return info


def strategy_exit_block(
    *,
    entry_fill_ts: datetime | None,
    entry_plan_id: UUID | None,
    current_plan_id: UUID,
    entry_bar_ts: datetime | None,
    evaluation_bar_ts: datetime,
) -> str | None:
    """Why a strategy-driven EXIT must not fire right now (None = allowed).

    - ``not_owner``: the open position was opened by ANOTHER plan. Positions
      live on a shared per-owner account, so without this a fast plan can
      strategy-exit a slow plan's position seconds after the entry (the
      14-second ATOM/USDT incident). Each plan manages its own position at
      its own horizon/cadence.
    - ``entry_bar``: the entry was filled from THIS very bar's close — the
      same data cannot both open and close the position. Also the safety net
      for legacy entries stamped without a plan_id.

    Hard stop and take-profit never pass through here: a valid price
    condition must always be able to close a position, whoever evaluates it.
    """
    if entry_fill_ts is None:
        return None
    if entry_plan_id is not None and entry_plan_id != current_plan_id:
        return "not_owner"
    if entry_bar_ts is not None and entry_bar_ts >= evaluation_bar_ts:
        return "entry_bar"
    return None


def stop_hit(
    close: Decimal,
    avg_entry: Decimal,
    stop_loss_pct: Decimal,
    peak: Decimal | None = None,
    trailing_active: bool = False,
) -> bool:
    """True when `close` has breached the hard stop below the average entry.

    `stop_loss_pct` is a percent (e.g. `3` for 3%). Close-based, matching
    the fill model used everywhere else in the paper stack. With
    `trailing_active` the level is the ratcheted peak-based one.
    """
    level = stop_level(avg_entry, stop_loss_pct, peak=peak, trailing_active=trailing_active)
    return level is not None and close <= level


def take_profit_hit(close: Decimal, avg_entry: Decimal, take_profit_pct: Decimal) -> bool:
    """True when `close` has reached the fixed take-profit above entry.

    `take_profit_pct` is a percent (e.g. `4` for +4%). Values <= 0 disable
    the check (returns False), mirroring the stop's zero-disables rule.
    """
    if avg_entry <= ZERO or take_profit_pct <= ZERO:
        return False
    return close >= avg_entry * (Decimal("1") + take_profit_pct / Decimal("100"))


def param_pct(params: dict, key: str) -> Decimal:
    """Percent-valued leg param as Decimal; absent/garbage/<=0 -> ZERO (off)."""
    raw = params.get(key)
    if raw is None or isinstance(raw, bool):
        return ZERO
    try:
        value = Decimal(str(raw))
    except Exception:
        return ZERO
    return value if value > ZERO else ZERO


def param_bool(params: dict, key: str) -> bool:
    """Truthy leg param: True, or the strings \"true\"/\"yes\"/\"1\" (case-insensitive)."""
    raw = params.get(key)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    if isinstance(raw, str):
        return raw.strip().lower() in {"true", "yes", "1"}
    return False


def cooldown_active(
    last_stop_bar_ts: datetime | None,
    bar_ts: datetime,
    cooldown_bars: int,
    timeframe_seconds: int,
) -> bool:
    """True while a symbol is still inside its post-stop re-entry cooldown.

    Cooldown is measured in bars from the bar the hard stop fired on:
    `(bar_ts - last_stop_bar_ts) < cooldown_bars * timeframe_seconds`.
    """
    if last_stop_bar_ts is None or cooldown_bars <= 0:
        return False
    return (bar_ts - last_stop_bar_ts).total_seconds() < cooldown_bars * timeframe_seconds
