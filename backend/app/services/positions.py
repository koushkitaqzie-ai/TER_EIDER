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


def stop_hit(close: Decimal, avg_entry: Decimal, stop_loss_pct: Decimal) -> bool:
    """True when `close` has breached the hard stop below the average entry.

    `stop_loss_pct` is a percent (e.g. `3` for 3%). Close-based, matching
    the fill model used everywhere else in the paper stack.
    """
    if avg_entry <= ZERO or stop_loss_pct <= ZERO:
        return False
    return close <= avg_entry * (Decimal("1") - stop_loss_pct / Decimal("100"))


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
