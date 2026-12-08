import hashlib
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import (
    CurrentUser,
    DatabaseSession,
    ProtectedUser,
)
from app.core.constants import (
    TIMEFRAME_SECONDS,
    IngestKind,
    IngestStatus,
)
from app.core.errors import (
    ConflictError,
    NotFoundError,
)
from app.models.audit import AuditLog
from app.models.feed import (
    ExchangeInstrument,
    IngestJob,
)
from app.models.market import MarketDataset
from app.schemas.base import (
    DatasetCreate,
    DatasetView,
    IngestJobCreate,
    IngestJobView,
    InstrumentSyncRequest,
    Message,
    WarmupRequest,
)

router = APIRouter(prefix="/feed", tags=["feed"])


@router.get("/datasets", response_model=list[DatasetView])
async def datasets(
    session: DatabaseSession,
    user: CurrentUser,
) -> list[DatasetView]:
    rows = list(
        (
            await session.execute(
                select(MarketDataset).where(MarketDataset.user_id == user.id).order_by(MarketDataset.name)
            )
        ).scalars()
    )
    return [DatasetView.model_validate(row) for row in rows]


@router.post(
    "/datasets",
    response_model=DatasetView,
    status_code=201,
)
async def create_dataset(
    body: DatasetCreate,
    session: DatabaseSession,
    user: ProtectedUser,
) -> DatasetView:
    instrument = await session.get(
        ExchangeInstrument,
        body.instrument_id,
    )
    if instrument is None:
        raise NotFoundError("exchange instrument")

    existing = (
        await session.execute(
            select(MarketDataset).where(
                MarketDataset.user_id == user.id,
                MarketDataset.name == body.name,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(
            code="dataset_name_exists",
            message="dataset name already exists",
        )

    row = MarketDataset(
        user_id=user.id,
        name=body.name,
        exchange_code=instrument.exchange_code,
        symbol=instrument.symbol_internal,
        base_asset=instrument.base_asset,
        quote_asset=instrument.quote_asset,
        timeframe=body.timeframe,
        source=f"{instrument.exchange_code}:public",
        instrument_id=instrument.id,
        checksum=hashlib.sha256(b"").hexdigest(),
    )
    session.add(row)
    await session.flush()
    session.add(
        AuditLog(
            user_id=user.id,
            action="dataset.create",
            target_type="market_dataset",
            target_id=str(row.id),
            outcome="created",
            detail={
                "name": row.name,
                "symbol": row.symbol,
                "timeframe": row.timeframe,
            },
        )
    )
    await session.commit()
    await session.refresh(row)
    return DatasetView.model_validate(row)


@router.post(
    "/warmup",
    response_model=list[IngestJobView],
    status_code=201,
)
async def warmup_datasets(
    body: WarmupRequest,
    session: DatabaseSession,
    user: ProtectedUser,
) -> list[IngestJobView]:
    """Queue one deep BACKFILL (+ a TAIL that keeps it current) per dataset.

    Reports of the form `insufficient_history` mean the stored candle count is
    below a strategy's warmup. A single TAIL job only pulls the newest bars, so
    this endpoint rewinds each dataset to `history_bars` bars behind its newest
    candle and lets the feed worker page through them in >=1000-bar batches.
    """
    if not body.dataset_ids:
        raise ConflictError(code="empty_dataset_list", message="dataset_ids must not be empty")
    datasets = list(
        (
            await session.execute(
                select(MarketDataset).where(
                    MarketDataset.user_id == user.id,
                    MarketDataset.id.in_(body.dataset_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    found = {row.id for row in datasets}
    missing = [str(item) for item in body.dataset_ids if item not in found]
    if missing:
        raise NotFoundError(f"datasets: {', '.join(missing)}")

    rows: list[IngestJob] = []
    now = datetime.now(UTC)
    for dataset in datasets:
        if dataset.instrument_id is None:
            raise ConflictError(
                code="dataset_has_no_instrument",
                message=f"dataset {dataset.name} is not linked to an instrument",
            )
        step = TIMEFRAME_SECONDS[dataset.timeframe]
        anchor = body.range_end or dataset.last_ts or now
        start = anchor - timedelta(seconds=step * body.history_bars)
        backfill = IngestJob(
            user_id=user.id,
            kind=IngestKind.BACKFILL.value,
            exchange_code=dataset.exchange_code,
            instrument_id=dataset.instrument_id,
            dataset_id=dataset.id,
            status=IngestStatus.PENDING.value,
            priority=body.priority,
            range_start=start,
            range_end=anchor,
            cursor_ts=start,
            max_batches_per_run=body.max_batches_per_run,
            not_before=now,
        )
        tail = IngestJob(
            user_id=user.id,
            kind=IngestKind.TAIL.value,
            exchange_code=dataset.exchange_code,
            instrument_id=dataset.instrument_id,
            dataset_id=dataset.id,
            status=IngestStatus.PENDING.value,
            priority=min(body.priority + 1, 1000),
            max_batches_per_run=body.max_batches_per_run,
            not_before=now + timedelta(seconds=60),
        )
        session.add_all([backfill, tail])
        rows.extend([backfill, tail])
        session.add(
            AuditLog(
                user_id=user.id,
                action="ingest_job.warmup",
                target_type="market_dataset",
                target_id=str(dataset.id),
                outcome="queued",
                detail={
                    "history_bars": body.history_bars,
                    "range_start": start.isoformat(),
                    "range_end": anchor.isoformat(),
                },
            )
        )
    await session.commit()
    for row in rows:
        await session.refresh(row)
    return [IngestJobView.model_validate(row) for row in rows]


@router.post(
    "/instrument-sync",
    response_model=IngestJobView,
    status_code=201,
)
async def instrument_sync(
    body: InstrumentSyncRequest,
    session: DatabaseSession,
    user: ProtectedUser,
) -> IngestJobView:
    row = IngestJob(
        user_id=user.id,
        kind=IngestKind.INSTRUMENT_SYNC.value,
        exchange_code=body.exchange_code,
        status=IngestStatus.PENDING.value,
        not_before=datetime.now(UTC),
        priority=1,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return IngestJobView.model_validate(row)


@router.post(
    "/jobs",
    response_model=IngestJobView,
    status_code=201,
)
async def create_job(
    body: IngestJobCreate,
    session: DatabaseSession,
    user: ProtectedUser,
) -> IngestJobView:
    dataset = await session.get(
        MarketDataset,
        body.dataset_id,
    )
    if dataset is None or dataset.user_id != user.id:
        raise NotFoundError("dataset")
    if dataset.instrument_id is None:
        raise ConflictError(
            code="dataset_has_no_instrument",
            message="dataset is not linked to an instrument",
        )
    if body.range_start is not None and body.range_end is not None and body.range_start >= body.range_end:
        raise ConflictError(
            code="invalid_ingest_range",
            message="range_start must be before range_end",
        )

    row = IngestJob(
        user_id=user.id,
        kind=body.kind.value,
        exchange_code=dataset.exchange_code,
        instrument_id=dataset.instrument_id,
        dataset_id=dataset.id,
        status=IngestStatus.PENDING.value,
        priority=body.priority,
        range_start=body.range_start,
        range_end=body.range_end,
        cursor_ts=body.range_start,
        max_batches_per_run=body.max_batches_per_run,
        not_before=datetime.now(UTC),
    )
    session.add(row)
    session.add(
        AuditLog(
            user_id=user.id,
            action="ingest_job.create",
            target_type="ingest_job",
            target_id=str(row.id),
            outcome="queued",
            detail={
                "kind": row.kind,
                "dataset_id": str(dataset.id),
            },
        )
    )
    await session.commit()
    await session.refresh(row)
    return IngestJobView.model_validate(row)


@router.get("/jobs", response_model=list[IngestJobView])
async def jobs(
    session: DatabaseSession,
    user: CurrentUser,
) -> list[IngestJobView]:
    rows = list(
        (
            await session.execute(
                select(IngestJob)
                .where(IngestJob.user_id == user.id)
                .order_by(IngestJob.created_at.desc())
                .limit(200)
            )
        ).scalars()
    )
    return [IngestJobView.model_validate(row) for row in rows]


@router.post(
    "/jobs/{job_id}/cancel",
    response_model=Message,
)
async def cancel_job(
    job_id: uuid.UUID,
    session: DatabaseSession,
    user: ProtectedUser,
) -> Message:
    row = await session.get(IngestJob, job_id)
    if row is None or row.user_id != user.id:
        raise NotFoundError("ingest job")
    if row.status in {
        IngestStatus.COMPLETED.value,
        IngestStatus.FAILED.value,
        IngestStatus.CANCELLED.value,
    }:
        raise ConflictError(
            code="job_is_terminal",
            message="terminal job cannot be cancelled",
        )
    row.status = IngestStatus.CANCELLED.value
    row.finished_at = datetime.now(UTC)
    session.add(
        AuditLog(
            user_id=user.id,
            action="ingest_job.cancel",
            target_type="ingest_job",
            target_id=str(row.id),
            outcome="cancelled",
            detail={},
        )
    )
    await session.commit()
    return Message(message="job cancelled")
