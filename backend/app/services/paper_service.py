from dataclasses import replace
from decimal import Decimal

from sqlalchemy import select

from app.core.constants import Environment, OrderSide
from app.core.environments import resolve
from app.core.errors import StaleQuote
from app.models.feed import ExchangeInstrument
from app.models.simulation import Instrument, SimulationAccount, Wallet
from app.services import demo_service, equity, quotes
from app.services import simulation_broker as broker


async def ensure_instrument(
    session, account: SimulationAccount, exchange_instrument: ExchangeInstrument
) -> Instrument:
    row = (
        await session.execute(
            select(Instrument).where(
                Instrument.account_id == account.id,
                Instrument.symbol == exchange_instrument.symbol_internal,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = Instrument(
            account_id=account.id,
            symbol=exchange_instrument.symbol_internal,
            base_asset=exchange_instrument.base_asset,
            quote_asset=exchange_instrument.quote_asset,
            tick_size=exchange_instrument.tick_size,
            qty_step=exchange_instrument.qty_step,
            min_qty=exchange_instrument.min_qty,
            min_notional=exchange_instrument.min_notional,
            is_active=exchange_instrument.is_tradable,
        )
        session.add(row)
    else:
        row.tick_size = exchange_instrument.tick_size
        row.qty_step = exchange_instrument.qty_step
        row.min_qty = exchange_instrument.min_qty
        row.min_notional = exchange_instrument.min_notional
        row.is_active = exchange_instrument.is_tradable
    await session.flush()
    return row


async def free_base_balance(session, account: SimulationAccount, asset: str) -> Decimal:
    wallet = (
        await session.execute(select(Wallet).where(Wallet.account_id == account.id, Wallet.asset == asset))
    ).scalar_one_or_none()
    return wallet.available if wallet else Decimal("0")


async def account_equity_live(session, account: SimulationAccount) -> dict:
    return await equity.account_equity_view(session, account)


async def portfolio_state(session, account: SimulationAccount, view: dict):
    return await equity.portfolio_state(session, account, view)


async def place_paper_order(
    session,
    account: SimulationAccount,
    instrument: Instrument,
    request: broker.OrderRequest,
    policy=None,
    horizon: str = "short",
    stop_distance_pct: Decimal = Decimal("3"),
    cluster_of: dict[str, str] | None = None,
):
    if resolve(account.environment) is not Environment.PAPER:
        raise ValueError("paper_service accepts PAPER accounts only")
    quote = await quotes.fresh_quote(session, account.exchange_code, instrument.symbol)
    if quote.ask <= quote.bid:
        raise StaleQuote(instrument.symbol, 0, 0)
    reference = quote.ask if request.side is OrderSide.BUY else quote.bid
    quantity, decision = await demo_service.risk_gate(
        session,
        account,
        instrument,
        request,
        policy,
        horizon,
        stop_distance_pct,
        reference_price=reference,
        equity_view=await account_equity_live(session, account),
        cluster_of=cluster_of or {},
    )
    if quantity is None:
        return await demo_service.record_rejection(
            session,
            account,
            instrument,
            request,
            decision.reject_code.value if decision and decision.reject_code else "risk_rejected",
        )
    order = await demo_service.place_order(
        session,
        account,
        instrument,
        replace(request, quantity=quantity),
        quote_override=broker.Quote(
            symbol=instrument.symbol,
            bid=quote.bid,
            ask=quote.ask,
            mid=quote.mid,
            ts=quote.as_of,
        ),
    )
    await equity.mark_equity(session, account)
    return order
