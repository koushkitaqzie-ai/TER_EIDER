import uuid

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import (
    CurrentUser,
    DatabaseSession,
    ProtectedUser,
)
from app.core.constants import Environment
from app.core.errors import (
    ConflictError,
    NotFoundError,
)
from app.models.simulation import (
    Instrument,
    SimulationAccount,
    Wallet,
)
from app.schemas.base import (
    ManualOrderCreate,
    OrderView,
    SimulationAccountCreate,
    SimulationAccountView,
)
from app.services import demo_service
from app.services.simulation_broker import OrderRequest

router = APIRouter(prefix="/demo", tags=["demo"])


@router.post(
    "/accounts",
    response_model=SimulationAccountView,
    status_code=201,
)
async def create_demo_account(
    body: SimulationAccountCreate,
    session: DatabaseSession,
    user: ProtectedUser,
) -> SimulationAccountView:
    row = SimulationAccount(
        user_id=user.id,
        name=body.name,
        environment=Environment.DEMO.value,
        exchange_code=body.exchange_code,
        quote_asset=body.quote_asset.upper(),
        initial_balance=body.initial_balance,
        taker_fee_bps=body.taker_fee_bps,
        slippage_bps=body.slippage_bps,
    )
    session.add(row)
    await session.flush()
    session.add(
        Wallet(
            account_id=row.id,
            asset=row.quote_asset,
            available=row.initial_balance,
            locked=0,
        )
    )
    await session.commit()
    await session.refresh(row)
    return SimulationAccountView.model_validate(row)


@router.get(
    "/accounts",
    response_model=list[SimulationAccountView],
)
async def demo_accounts(
    session: DatabaseSession,
    user: CurrentUser,
) -> list[SimulationAccountView]:
    rows = list(
        (
            await session.execute(
                select(SimulationAccount).where(
                    SimulationAccount.user_id == user.id,
                    SimulationAccount.environment == Environment.DEMO.value,
                )
            )
        ).scalars()
    )
    return [SimulationAccountView.model_validate(row) for row in rows]


@router.post(
    "/accounts/{account_id}/orders",
    response_model=OrderView,
)
async def demo_order(
    account_id: uuid.UUID,
    body: ManualOrderCreate,
    session: DatabaseSession,
    user: ProtectedUser,
) -> OrderView:
    account = await session.get(
        SimulationAccount,
        account_id,
    )
    if account is None or account.user_id != user.id or account.environment != Environment.DEMO.value:
        raise NotFoundError("demo account")

    instrument = await session.get(
        Instrument,
        body.instrument_id,
    )
    if instrument is None or instrument.account_id != account.id:
        raise NotFoundError("instrument")

    if body.order_type.value == "limit" and body.limit_price is None:
        raise ConflictError(
            code="limit_price_required",
            message="limit order requires limit_price",
        )

    order = await demo_service.place_order(
        session,
        account,
        instrument,
        OrderRequest(
            client_order_id=body.client_order_id,
            side=body.side,
            order_type=body.order_type,
            quantity=body.quantity,
            limit_price=body.limit_price,
        ),
    )
    await session.commit()
    await session.refresh(order)
    return OrderView.model_validate(order)
