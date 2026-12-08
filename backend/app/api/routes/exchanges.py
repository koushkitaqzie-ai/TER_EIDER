from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import CurrentUser, DatabaseSession
from app.models.feed import ExchangeInstrument
from app.schemas.base import ExchangeView, InstrumentView
from app.services.exchange import registry

router = APIRouter(prefix="/exchanges", tags=["exchanges"])


@router.get("", response_model=list[ExchangeView])
async def exchanges(
    user: CurrentUser,
) -> list[ExchangeView]:
    del user
    output: list[ExchangeView] = []
    for code, adapter_type in sorted(registry.ADAPTERS.items()):
        output.append(
            ExchangeView(
                code=code,
                implemented=True,
                public_market_data_only=True,
                timeframes=sorted(adapter_type.capabilities.timeframes),
                max_candles_per_request=(adapter_type.capabilities.max_candles_per_request),
            )
        )
    for code, message in sorted(registry.UNIMPLEMENTED.items()):
        output.append(
            ExchangeView(
                code=code,
                implemented=False,
                public_market_data_only=True,
                timeframes=[],
                message=message,
            )
        )
    return output


@router.get(
    "/{exchange_code}/instruments",
    response_model=list[InstrumentView],
)
async def instruments(
    exchange_code: str,
    session: DatabaseSession,
    user: CurrentUser,
) -> list[InstrumentView]:
    del user
    rows = list(
        (
            await session.execute(
                select(ExchangeInstrument)
                .where(ExchangeInstrument.exchange_code == exchange_code)
                .order_by(ExchangeInstrument.symbol_internal)
            )
        ).scalars()
    )
    return [InstrumentView.model_validate(row) for row in rows]
