from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from app.core.constants import OrderSide, OrderStatus
from app.core.decimals import ZERO
from app.core.environments import assert_no_real_money, resolve
from app.models.simulation import DecisionRecord, Instrument, Order, SimulationAccount
from app.services import equity
from app.services import simulation_broker as broker
from app.services.portfolio_service import risk_policy_of
from app.services.risk import evaluate


async def synthetic_quote(session, account: SimulationAccount, instrument: Instrument) -> broker.Quote:
    from app.models.market import MarketCandle, MarketDataset

    row = (
        await session.execute(
            select(MarketCandle.close, MarketCandle.ts)
            .join(MarketDataset, MarketDataset.id == MarketCandle.dataset_id)
            .where(
                MarketDataset.symbol == instrument.symbol,
                MarketDataset.exchange_code == account.exchange_code,
            )
            .order_by(MarketCandle.ts.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        raise ValueError(f"no stored close for {instrument.symbol}")
    half_spread = row.close * Decimal("0.00025")
    return broker.Quote(
        symbol=instrument.symbol,
        bid=row.close - half_spread,
        ask=row.close + half_spread,
        mid=row.close,
        ts=row.ts,
    )


async def record_rejection(
    session,
    account: SimulationAccount,
    instrument: Instrument,
    request: broker.OrderRequest,
    reason: str,
) -> Order:
    existing = (
        await session.execute(
            select(Order).where(
                Order.account_id == account.id,
                Order.client_order_id == request.client_order_id,
            )
        )
    ).scalar_one_or_none()
    if existing:
        return existing
    order = Order(
        account_id=account.id,
        instrument_id=instrument.id,
        environment=account.environment,
        client_order_id=request.client_order_id,
        side=request.side.value,
        order_type=request.order_type.value,
        quantity=request.quantity,
        limit_price=request.limit_price,
        status=OrderStatus.REJECTED.value,
        reject_reason=reason,
        filled_quantity=ZERO,
        resolved_at=datetime.now(UTC),
    )
    session.add(order)
    session.add(
        DecisionRecord(
            account_id=account.id,
            environment=account.environment,
            kind="order_request",
            outcome="rejected",
            reason=reason,
            payload={
                "client_order_id": request.client_order_id,
                "symbol": instrument.symbol,
                "side": request.side.value,
                "quantity": str(request.quantity),
            },
        )
    )
    await session.flush()
    return order


async def risk_gate(
    session,
    account: SimulationAccount,
    instrument: Instrument,
    request: broker.OrderRequest,
    policy,
    horizon: str,
    stop_distance_pct: Decimal,
    *,
    reference_price: Decimal | None = None,
    equity_view: dict | None = None,
    cluster_of: dict[str, str] | None = None,
):
    if request.side is OrderSide.SELL or policy is None:
        return request.quantity, None
    view = equity_view or await equity.account_equity_view(session, account)
    state = await equity.portfolio_state(session, account, view)
    state = equity.with_clusters(state, cluster_of or {}, account.quote_asset)
    quote = reference_price or (await synthetic_quote(session, account, instrument)).ask
    requested_quote = request.quantity * quote
    cluster = (cluster_of or {}).get(instrument.symbol, instrument.symbol)
    decision = evaluate(
        state, risk_policy_of(policy), instrument.symbol, cluster, requested_quote, stop_distance_pct
    )
    if decision.approved_quote <= ZERO:
        return None, decision
    return decision.approved_quote / quote, decision


async def place_order(
    session,
    account: SimulationAccount,
    instrument: Instrument,
    request: broker.OrderRequest,
    *,
    quote_override: broker.Quote | None = None,
) -> Order:
    env = resolve(account.environment)
    assert_no_real_money(env)
    quote = quote_override or await synthetic_quote(session, account, instrument)
    order = await broker.execute(session, account, instrument, request, quote)
    session.add(
        DecisionRecord(
            account_id=account.id,
            environment=account.environment,
            kind="order_result",
            outcome=order.status,
            reason=order.reject_reason,
            payload={
                "order_id": str(order.id),
                "client_order_id": order.client_order_id,
                "symbol": instrument.symbol,
                "filled_quantity": str(order.filled_quantity),
                "avg_fill_price": str(order.avg_fill_price) if order.avg_fill_price else None,
            },
        )
    )
    return order
