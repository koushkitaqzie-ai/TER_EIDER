from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import delete, select

from app.core.constants import Environment, OrderSide
from app.core.environments import resolve
from app.core.errors import StaleQuote
from app.models.account import User
from app.models.audit import AuditLog
from app.models.feed import ExchangeInstrument
from app.models.live import AccountEquityMark, PaperPlan, PlanCycle
from app.models.simulation import (
    DecisionRecord,
    Fill,
    Instrument,
    Order,
    SimulationAccount,
    Wallet,
)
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


async def resolve_primary_paper_account(session) -> SimulationAccount | None:
    """Pick the owner's trading wallet: the plan-linked PAPER account first,
    otherwise the newest active PAPER account. `None` means no wallet exists yet."""
    plan_account_id = (
        await session.execute(select(PaperPlan.account_id).order_by(PaperPlan.updated_at.desc()).limit(1))
    ).scalar_one_or_none()
    if plan_account_id is not None:
        account = await session.get(SimulationAccount, plan_account_id)
        if account is not None and account.is_active and account.environment == Environment.PAPER.value:
            return account
    return (
        await session.execute(
            select(SimulationAccount)
            .where(
                SimulationAccount.environment == Environment.PAPER.value,
                SimulationAccount.is_active.is_(True),
            )
            .order_by(SimulationAccount.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def reset_paper_wallet(
    session,
    *,
    new_balance: Decimal,
    admin_telegram_id: int,
    account: SimulationAccount | None,
) -> dict:
    """Owner-confirmed PAPER wallet reset: wipe trading history and re-fund.

    When `account` is None a brand-new PAPER wallet is created for the active
    owner with `new_balance`. Otherwise the existing account is row-locked, its
    trading history (orders, fills, decision records, equity marks and plan
    cycles) is deleted, and its wallets are re-funded to `new_balance`.

    Must run inside the caller's transaction; commits are owned by the caller.
    """
    if account is None:
        owner = (
            await session.execute(
                select(User).where(User.is_active.is_(True)).order_by(User.created_at.asc()).limit(1)
            )
        ).scalar_one_or_none()
        if owner is None:
            raise LookupError("no active owner user for a new paper wallet")
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
        account = SimulationAccount(
            user_id=owner.id,
            name=f"paper-wallet-{stamp}",
            environment=Environment.PAPER.value,
            exchange_code="binance",
            quote_asset="USDT",
            initial_balance=new_balance,
            taker_fee_bps=10,
            slippage_bps=5,
        )
        session.add(account)
        await session.flush()
        session.add(
            Wallet(
                account_id=account.id,
                asset=account.quote_asset,
                available=new_balance,
                locked=Decimal("0"),
            )
        )
        session.add(
            AuditLog(
                user_id=owner.id,
                action="wallet.create.telegram",
                target_type="simulation_account",
                target_id=str(account.id),
                outcome="created",
                detail={
                    "new_balance": str(new_balance),
                    "telegram_admin_id": admin_telegram_id,
                },
            )
        )
        await session.flush()
        return {
            "created": True,
            "account": account,
            "old_balance": None,
            "new_balance": new_balance,
            "orders_deleted": 0,
            "fills_deleted": 0,
            "decisions_deleted": 0,
            "marks_deleted": 0,
            "cycles_deleted": 0,
        }

    locked = await session.get(SimulationAccount, account.id, with_for_update=True)
    if locked is None:
        raise LookupError("paper account disappeared before reset")
    if locked.environment != Environment.PAPER.value:
        raise ValueError("reset_paper_wallet accepts PAPER accounts only")

    old_balance = locked.initial_balance
    locked.initial_balance = new_balance

    wallets = list(
        (await session.execute(select(Wallet).where(Wallet.account_id == locked.id).with_for_update()))
        .scalars()
        .all()
    )
    quote_seen = False
    for wallet in wallets:
        if wallet.asset == locked.quote_asset:
            quote_seen = True
            wallet.available = new_balance
            wallet.locked = Decimal("0")
        else:
            wallet.available = Decimal("0")
            wallet.locked = Decimal("0")
    if not quote_seen:
        session.add(
            Wallet(
                account_id=locked.id,
                asset=locked.quote_asset,
                available=new_balance,
                locked=Decimal("0"),
            )
        )

    fills_deleted = (
        await session.execute(
            delete(Fill).where(Fill.order_id.in_(select(Order.id).where(Order.account_id == locked.id)))
        )
    ).rowcount or 0
    orders_deleted = (await session.execute(delete(Order).where(Order.account_id == locked.id))).rowcount or 0
    decisions_deleted = (
        await session.execute(delete(DecisionRecord).where(DecisionRecord.account_id == locked.id))
    ).rowcount or 0
    marks_deleted = (
        await session.execute(delete(AccountEquityMark).where(AccountEquityMark.account_id == locked.id))
    ).rowcount or 0
    cycles_deleted = (
        await session.execute(
            delete(PlanCycle).where(
                PlanCycle.plan_id.in_(select(PaperPlan.id).where(PaperPlan.account_id == locked.id))
            )
        )
    ).rowcount or 0

    session.add(
        AuditLog(
            user_id=locked.user_id,
            action="wallet.reset.telegram",
            target_type="simulation_account",
            target_id=str(locked.id),
            outcome="reset",
            detail={
                "old_initial_balance": str(old_balance),
                "new_initial_balance": str(new_balance),
                "telegram_admin_id": admin_telegram_id,
                "deleted": {
                    "fills": fills_deleted,
                    "orders": orders_deleted,
                    "decisions": decisions_deleted,
                    "equity_marks": marks_deleted,
                    "plan_cycles": cycles_deleted,
                },
            },
        )
    )
    await session.flush()
    return {
        "created": False,
        "account": locked,
        "old_balance": old_balance,
        "new_balance": new_balance,
        "orders_deleted": orders_deleted,
        "fills_deleted": fills_deleted,
        "decisions_deleted": decisions_deleted,
        "marks_deleted": marks_deleted,
        "cycles_deleted": cycles_deleted,
    }
