import uuid
from datetime import datetime

from sqlalchemy import select

from app.core.constants import DatasetStatus
from app.core.errors import DataValidationError
from app.models.market import MarketCandle, MarketDataset
from app.services.backtest_engine import Bar


def _bar(row: MarketCandle) -> Bar:
    return Bar(row.ts, row.open, row.high, row.low, row.close, row.volume)


async def load_bars(session, dataset_id: uuid.UUID) -> list[Bar]:
    dataset = await session.get(MarketDataset, dataset_id)
    if dataset is None:
        raise DataValidationError("dataset not found")
    if dataset.status == DatasetStatus.QUARANTINED.value:
        raise DataValidationError("dataset is quarantined", {"dataset_id": str(dataset_id)})
    rows = (
        (
            await session.execute(
                select(MarketCandle).where(MarketCandle.dataset_id == dataset_id).order_by(MarketCandle.ts)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        raise DataValidationError("dataset has no candles")
    return [_bar(row) for row in rows]


async def load_recent_bars(session, dataset_id: uuid.UUID, through: datetime, count: int) -> list[Bar]:
    rows = (
        (
            await session.execute(
                select(MarketCandle)
                .where(MarketCandle.dataset_id == dataset_id, MarketCandle.ts <= through)
                .order_by(MarketCandle.ts.desc())
                .limit(count)
            )
        )
        .scalars()
        .all()
    )
    return [_bar(row) for row in reversed(rows)]


async def load_rows(session, dataset_id: uuid.UUID) -> list[MarketCandle]:
    return list(
        (
            await session.execute(
                select(MarketCandle).where(MarketCandle.dataset_id == dataset_id).order_by(MarketCandle.ts)
            )
        )
        .scalars()
        .all()
    )
