from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from app.core.constants import OrderSide, OrderStatus, OrderType
from app.core.decimals import BPS, ZERO, quantize_down
from app.models.simulation import Fill, Instrument, Order, SimulationAccount, Wallet


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    mid: Decimal
    ts: datetime


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    side: OrderSide
    order_type: OrderType
    quantity: Decimal
    limit_price: Decimal | None = None


async def _wallet(session, account_id, asset: str, lock: bool = True) -> Wallet:
    stmt = select(Wallet).where(Wallet.account_id == account_id, Wallet.asset == asset)
    if lock:
        stmt = stmt.with_for_update()
    wallet = (await session.execute(stmt)).scalar_one_or_none()
    if wallet is None:
        wallet = Wallet(account_id=account_id, asset=asset, available=ZERO, locked=ZERO)
        session.add(wallet)
        await session.flush()
    return wallet


async def execute(
    session,
    account: SimulationAccount,
    instrument: Instrument,
    request: OrderRequest,
    quote: Quote,
) -> Order:
    existing = (
        await session.execute(
            select(Order).where(
                Order.account_id == account.id,
                Order.client_order_id == request.client_order_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    quantity = quantize_down(request.quantity, instrument.qty_step)
    order = Order(
        account_id=account.id,
        instrument_id=instrument.id,
        environment=account.environment,
        client_order_id=request.client_order_id,
        side=request.side.value,
        order_type=request.order_type.value,
        quantity=max(quantity, request.quantity if quantity == ZERO else quantity),
        limit_price=request.limit_price,
        status=OrderStatus.NEW.value,
        filled_quantity=ZERO,
        submitted_at=datetime.now(UTC),
    )
    session.add(order)
    await session.flush()

    if quantity < instrument.min_qty:
        order.status = OrderStatus.REJECTED.value
        order.reject_reason = "below_min_qty"
        order.resolved_at = datetime.now(UTC)
        return order

    market_price = quote.ask if request.side is OrderSide.BUY else quote.bid
    if request.order_type is OrderType.LIMIT:
        if request.limit_price is None:
            order.status = OrderStatus.REJECTED.value
            order.reject_reason = "limit_price_required"
            order.resolved_at = datetime.now(UTC)
            return order
        marketable = (
            request.limit_price >= quote.ask
            if request.side is OrderSide.BUY
            else request.limit_price <= quote.bid
        )
        if not marketable:
            order.status = OrderStatus.NEW.value
            return order
        market_price = (
            min(request.limit_price, quote.ask)
            if request.side is OrderSide.BUY
            else max(request.limit_price, quote.bid)
        )

    notional = quantity * market_price
    if notional < instrument.min_notional:
        order.status = OrderStatus.REJECTED.value
        order.reject_reason = "below_min_notional"
        order.resolved_at = datetime.now(UTC)
        return order

    fee = notional * Decimal(account.taker_fee_bps) / BPS
    base = await _wallet(session, account.id, instrument.base_asset)
    # PAPER 1:1 FX: a symbol quoted in USD (AVA/USD, PEPE/USD) settles its
    # cash side in the account's own quote wallet (USDT), so a USDT-funded
    # paper account can trade dollar pairs without minting a second pool of
    # capital. Cash therefore lives in exactly one wallet; foreign-quote
    # wallets are never funded, so equity (quote wallet + positions) can
    # never double-count. USDT-quoted symbols are unaffected.
    cash_asset = (
        account.quote_asset if instrument.quote_asset != account.quote_asset else instrument.quote_asset
    )
    quote_wallet = await _wallet(session, account.id, cash_asset)

    if request.side is OrderSide.BUY:
        cost = notional + fee
        if quote_wallet.available < cost:
            order.status = OrderStatus.REJECTED.value
            order.reject_reason = "insufficient_cash"
            order.resolved_at = datetime.now(UTC)
            return order
        quote_wallet.available -= cost
        base.available += quantity
        fee_asset = cash_asset
    else:
        if base.available < quantity:
            order.status = OrderStatus.REJECTED.value
            order.reject_reason = "insufficient_base"
            order.resolved_at = datetime.now(UTC)
            return order
        base.available -= quantity
        quote_wallet.available += notional - fee
        fee_asset = cash_asset

    fill = Fill(
        order_id=order.id,
        quantity=quantity,
        price=market_price,
        fee_asset=fee_asset,
        fee_quantity=fee,
        filled_at=datetime.now(UTC),
    )
    session.add(fill)
    order.status = OrderStatus.FILLED.value
    order.filled_quantity = quantity
    order.avg_fill_price = market_price
    order.resolved_at = datetime.now(UTC)
    return order


__all__ = ["OrderRequest", "Quote", "execute", "quantize_down"]
