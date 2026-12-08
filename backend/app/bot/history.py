"""Deep candle-history provisioning for the Telegram bot.

A cold deployment only runs 1-minute `TAIL` jobs, so every strategy in the
watchlist report answers `insufficient_history` forever. The helpers here create
(previously missing) datasets for the watched symbols and queue a bounded,
deep `BACKFILL` plus a keeping-current `TAIL` job for each one.

The bot never fetches market data itself: it only enqueues `ingest_jobs`, which
are executed by the isolated `feed` worker, so the alert_worker keeps its
network boundary (`api.telegram.org` only).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import TIMEFRAME_SECONDS, IngestKind, IngestStatus
from app.models.bot import WatchlistItem
from app.models.feed import ExchangeInstrument, IngestJob
from app.models.market import MarketDataset

# 55-bar Donchian + regime/vol lookbacks fit comfortably inside this window.
DEFAULT_HISTORY_BARS = 1500
MAX_HISTORY_BARS = 20000
HISTORY_TIMEFRAME = "5m"
MAX_BATCHES_PER_RUN = 100


@dataclass(frozen=True)
class HistoryQueueSummary:
    queued: int
    already_warm: int
    skipped: int


async def _user_id(session: AsyncSession):
    """The bot is single-owner: reuse the dataset owner of any existing row."""
    existing = (await session.execute(select(MarketDataset.user_id).limit(1))).scalar_one_or_none()
    if existing is not None:
        return existing
    from app.models.account import User  # local import keeps module import cheap

    return (await session.execute(select(User.id).limit(1))).scalar_one_or_none()


async def _instrument_map(session: AsyncSession, exchange_code: str) -> dict[str, ExchangeInstrument]:
    rows = list(
        (
            await session.execute(
                select(ExchangeInstrument).where(
                    ExchangeInstrument.exchange_code == exchange_code,
                    ExchangeInstrument.is_tradable.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    return {row.symbol_internal: row for row in rows}


async def ensure_instruments_synced(session: AsyncSession, exchange_code: str = "binance") -> bool:
    """Queue an instrument sync when the exchange symbol list is empty/stale."""
    newest = (
        await session.execute(
            select(ExchangeInstrument.id).where(ExchangeInstrument.exchange_code == exchange_code).limit(1)
        )
    ).scalar_one_or_none()
    pending = (
        await session.execute(
            select(IngestJob.id).where(
                IngestJob.kind == IngestKind.INSTRUMENT_SYNC.value,
                IngestJob.exchange_code == exchange_code,
                IngestJob.status.in_(
                    [
                        IngestStatus.PENDING.value,
                        IngestStatus.RUNNING.value,
                        IngestStatus.PAUSED.value,
                        IngestStatus.BACKING_OFF.value,
                    ]
                ),
            )
        )
    ).scalar_one_or_none()
    if pending is not None or newest is not None:
        return False
    user_id = await _user_id(session)
    if user_id is None:
        return False
    session.add(
        IngestJob(
            user_id=user_id,
            kind=IngestKind.INSTRUMENT_SYNC.value,
            exchange_code=exchange_code,
            status=IngestStatus.PENDING.value,
            priority=1,
            not_before=datetime.now(UTC),
        )
    )
    await session.flush()
    return True


async def queue_history_jobs(
    session: AsyncSession,
    items: Iterable[WatchlistItem],
    *,
    history_bars: int = DEFAULT_HISTORY_BARS,
    timeframe: str = HISTORY_TIMEFRAME,
    now: datetime | None = None,
) -> tuple[int, int]:
    """Queue deep backfill jobs; returns `(queued, already_warm)`."""
    bars = max(120, min(int(history_bars), MAX_HISTORY_BARS))
    if timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"unsupported timeframe for history warmup: {timeframe!r}")
    now = now or datetime.now(UTC)
    summary = await queue_history_summary(session, items, history_bars=bars, timeframe=timeframe, now=now)
    return summary.queued, summary.already_warm


async def queue_history_summary(
    session: AsyncSession,
    items: Iterable[WatchlistItem],
    *,
    history_bars: int = DEFAULT_HISTORY_BARS,
    timeframe: str = HISTORY_TIMEFRAME,
    now: datetime | None = None,
) -> HistoryQueueSummary:
    bars = max(120, min(int(history_bars), MAX_HISTORY_BARS))
    if timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"unsupported timeframe for history warmup: {timeframe!r}")
    now = now or datetime.now(UTC)
    user_id = await _user_id(session)
    if user_id is None:
        return HistoryQueueSummary(0, 0, 0)

    instruments = await _instrument_map(session, "binance")
    step = TIMEFRAME_SECONDS[timeframe]
    queued = already = skipped = 0

    for item in items:
        instrument = instruments.get(item.symbol)
        if instrument is None:
            skipped += 1
            continue
        name = f"{item.symbol} {timeframe}"
        dataset = (
            await session.execute(
                select(MarketDataset).where(
                    MarketDataset.user_id == user_id,
                    MarketDataset.name == name,
                )
            )
        ).scalar_one_or_none()
        if dataset is None:
            dataset = MarketDataset(
                user_id=user_id,
                name=name,
                exchange_code=instrument.exchange_code,
                symbol=instrument.symbol_internal,
                base_asset=instrument.base_asset,
                quote_asset=instrument.quote_asset,
                timeframe=timeframe,
                source=f"{instrument.exchange_code}:public",
                instrument_id=instrument.id,
                checksum="0" * 64,
            )
            session.add(dataset)
            await session.flush()
        else:
            in_flight = (
                await session.execute(
                    select(IngestJob.id).where(
                        IngestJob.dataset_id == dataset.id,
                        IngestJob.kind == IngestKind.BACKFILL.value,
                        IngestJob.status.in_(
                            [
                                IngestStatus.PENDING.value,
                                IngestStatus.RUNNING.value,
                                IngestStatus.PAUSED.value,
                                IngestStatus.BACKING_OFF.value,
                            ]
                        ),
                    )
                )
            ).scalar_one_or_none()
            if in_flight is not None or (dataset.row_count or 0) >= bars:
                already += 1
                continue

        anchor = now
        start = anchor - timedelta(seconds=step * bars)
        session.add_all(
            [
                IngestJob(
                    user_id=user_id,
                    kind=IngestKind.BACKFILL.value,
                    exchange_code=instrument.exchange_code,
                    instrument_id=instrument.id,
                    dataset_id=dataset.id,
                    status=IngestStatus.PENDING.value,
                    priority=10,
                    range_start=start,
                    range_end=anchor,
                    cursor_ts=start,
                    max_batches_per_run=MAX_BATCHES_PER_RUN,
                    not_before=now,
                ),
                IngestJob(
                    user_id=user_id,
                    kind=IngestKind.TAIL.value,
                    exchange_code=instrument.exchange_code,
                    instrument_id=instrument.id,
                    dataset_id=dataset.id,
                    status=IngestStatus.PENDING.value,
                    priority=11,
                    max_batches_per_run=MAX_BATCHES_PER_RUN,
                    not_before=now + timedelta(seconds=60),
                ),
            ]
        )
        queued += 1
    await session.flush()
    return HistoryQueueSummary(queued=queued, already_warm=already, skipped=skipped)
