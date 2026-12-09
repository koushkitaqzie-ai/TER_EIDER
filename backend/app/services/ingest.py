import hashlib
import itertools
import json
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.constants import (
    CLOSE_GRACE_SECONDS,
    FINALITY_BARS,
    INGEST_ENGINE_VERSION,
    TIMEFRAME_SECONDS,
    IngestStatus,
)
from app.core.errors import ExchangeResponseInvalid, ExchangeUnavailable
from app.models.feed import DataConflict, ExchangeInstrument, IngestBatch, IngestJob
from app.models.market import MarketCandle, MarketDataset
from app.models.portfolio import StrategyCalibration
from app.services.exchange import registry
from app.services.exchange.base import dedupe_in_batch, drop_unclosed

# A job attempt is failed this many times (with exponential backoff) before it
# is parked as FAILED. Shared with the feed worker's instrument-sync retry.
MAX_JOB_ATTEMPTS = 5


def _digest_rows(rows) -> str:
    digest = hashlib.sha256()
    for row in rows:
        digest.update(
            f"{row.ts.isoformat()},{row.open},{row.high},{row.low},{row.close},{row.volume}\n".encode()
        )
    return digest.hexdigest()


def _calibration_checksum_matches(calibration, prefix) -> bool:
    """Does `calibration.data_checksum` still describe bars up to
    `calibrated_through`?

    Two writers exist for data_checksum:
    - research runs store the raw bar digest (`_digest_rows`);
    - scripts/refresh_calibrations.py stores a params-aware digest so two
      live param-variants of one strategy (e.g. mean_reversion under the
      ultra and short plans) can coexist under the table's unique key.

    Accept either scheme: a row only goes stale when the HISTORICAL bars
    up to calibrated_through actually changed (a rewrite), not because a
    new bar appended after calibration - which is what happened to every
    fresh row before this dual-scheme check (they were flagged stale on
    the next tail write and the scorer rejected with stale_calibration).
    """
    if _digest_rows(prefix) == calibration.data_checksum:
        return True
    digest = hashlib.sha256()
    digest.update(str(calibration.dataset_id).encode())
    digest.update(json.dumps(calibration.params, sort_keys=True).encode())
    for row in prefix:
        digest.update(row.ts.isoformat().encode())
        digest.update(str(row.close).encode())
    return digest.hexdigest()[:64] == calibration.data_checksum


def next_bar_due(timeframe: str, now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    step = TIMEFRAME_SECONDS[timeframe]
    epoch = int(now.timestamp())
    close = epoch - epoch % step + step
    return datetime.fromtimestamp(close + CLOSE_GRACE_SECONDS + 2, tz=UTC)


def response_clamped(
    raw_count: int,
    max_candles: int,
    first_ts: datetime | None,
    cursor: datetime | None,
    step_seconds: int,
) -> bool:
    """True when the exchange ignored our `since` and clamped to the recent
    window (kraken-style 720-candle clamp, Issue #33).

    Trip only on the clamp signature: a FULL-window response whose first
    candle starts far after the requested cursor. A short response means
    the exchange gave everything it has (e.g. a newly listed pair), so the
    cursor may legitimately jump to the listing date.
    """
    if cursor is None or first_ts is None or max_candles <= 0 or step_seconds <= 0:
        return False
    if raw_count < max_candles:
        return False
    skipped_bars = (first_ts - cursor).total_seconds() / step_seconds
    return skipped_bars > max_candles / 2


async def _write_candles(session, dataset, candles, job_id):
    if not candles:
        return 0, 0, 0
    values = [
        {
            "dataset_id": dataset.id,
            "ts": row.ts,
            "open": row.open,
            "high": row.high,
            "low": row.low,
            "close": row.close,
            "volume": row.volume,
        }
        for row in candles
    ]
    inserted_ts = list(
        (
            await session.execute(
                pg_insert(MarketCandle)
                .values(values)
                .on_conflict_do_nothing(index_elements=[MarketCandle.dataset_id, MarketCandle.ts])
                .returning(MarketCandle.ts)
            )
        ).scalars()
    )
    inserted_set = set(inserted_ts)
    duplicates = [row for row in candles if row.ts not in inserted_set]
    if not duplicates:
        return len(inserted_ts), 0, 0

    existing = {
        row.ts: row
        for row in (
            await session.execute(
                select(MarketCandle)
                .where(
                    MarketCandle.dataset_id == dataset.id,
                    MarketCandle.ts.in_([item.ts for item in duplicates]),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    }
    cutoff = datetime.now(UTC) - timedelta(seconds=TIMEFRAME_SECONDS[dataset.timeframe] * FINALITY_BARS)
    conflicts = 0
    for received in duplicates:
        stored = existing[received.ts]
        old = (stored.open, stored.high, stored.low, stored.close, stored.volume)
        new = (received.open, received.high, received.low, received.close, received.volume)
        if old == new:
            continue
        stored_json = {
            "open": str(stored.open),
            "high": str(stored.high),
            "low": str(stored.low),
            "close": str(stored.close),
            "volume": str(stored.volume),
        }
        if received.ts >= cutoff:
            stored.open, stored.high, stored.low, stored.close, stored.volume = new
            resolution = "updated_within_finality_window"
        else:
            conflicts += 1
            resolution = "kept_stored_value"
        session.add(
            DataConflict(
                dataset_id=dataset.id,
                job_id=job_id,
                ts=received.ts,
                resolution=resolution,
                stored=stored_json,
                received={
                    "open": str(received.open),
                    "high": str(received.high),
                    "low": str(received.low),
                    "close": str(received.close),
                    "volume": str(received.volume),
                },
            )
        )
    return len(inserted_ts), len(duplicates), conflicts


async def refresh_dataset_stats(session, dataset: MarketDataset) -> None:
    rows = list(
        (
            await session.execute(
                select(MarketCandle).where(MarketCandle.dataset_id == dataset.id).order_by(MarketCandle.ts)
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        dataset.row_count = 0
        dataset.first_ts = None
        dataset.last_ts = None
        dataset.gap_count = 0
        dataset.max_gap_bars = 0
        dataset.checksum = hashlib.sha256(b"").hexdigest()
        dataset.last_ingested_at = datetime.now(UTC)
        return

    step = TIMEFRAME_SECONDS[dataset.timeframe]
    gaps = 0
    max_gap = 0
    for previous, current in itertools.pairwise(rows):
        missing = int((current.ts - previous.ts).total_seconds()) // step - 1
        if missing > 0:
            gaps += 1
            max_gap = max(max_gap, missing)
    checksum = _digest_rows(rows)
    if checksum != dataset.checksum:
        dataset.content_revision += 1
    dataset.row_count = len(rows)
    dataset.first_ts = rows[0].ts
    dataset.last_ts = rows[-1].ts
    dataset.gap_count = gaps
    dataset.max_gap_bars = max_gap
    dataset.checksum = checksum
    dataset.last_ingested_at = datetime.now(UTC)

    calibrations = list(
        (
            await session.execute(
                select(StrategyCalibration).where(
                    StrategyCalibration.dataset_id == dataset.id,
                    StrategyCalibration.is_stale.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    for calibration in calibrations:
        prefix = [row for row in rows if row.ts <= calibration.calibrated_through]
        if not _calibration_checksum_matches(calibration, prefix):
            calibration.is_stale = True


async def _finish(session_factory, job_id, status, error=None):
    async with session_factory() as session:
        async with session.begin():
            job = await session.get(IngestJob, job_id)
            job.status = status.value
            job.last_error = error
            job.claimed_by = None
            job.claimed_at = None
            job.finished_at = datetime.now(UTC)
            if status in (
                IngestStatus.COMPLETED,
                IngestStatus.PAUSED,
                IngestStatus.CANCELLED,
            ):
                # Progress, not failure: restart the retry budget so a job
                # that ran fine for weeks is not parked FAILED on one blip.
                job.attempts = 0
    return status


async def _finish_failure(session_factory, job_id, error):
    """Record one failed attempt: back off and retry, or park as FAILED.

    Without this, a single transient HTTP error (429/5xx/transport, after the
    client's own four retries) permanently killed a long backfill — and the
    bootstrap one-shot guard would refuse to re-enqueue it, leaving the
    dataset shallow forever. Mirrors the instrument-sync retry policy.
    """
    now = datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            job = await session.get(IngestJob, job_id)
            job.attempts += 1
            job.last_error = (error or "")[:512] or None
            job.claimed_by = None
            job.claimed_at = None
            job.finished_at = now
            if job.attempts < MAX_JOB_ATTEMPTS:
                job.status = IngestStatus.BACKING_OFF.value
                job.not_before = now + timedelta(minutes=2 ** min(job.attempts, 5))
                return IngestStatus.BACKING_OFF
            job.status = IngestStatus.FAILED.value
            return IngestStatus.FAILED


async def run_job(session_factory, job_id: uuid.UUID):
    async with session_factory() as session:
        job = await session.get(IngestJob, job_id)
        if job is None:
            raise ValueError("ingest job does not exist")
        dataset = await session.get(MarketDataset, job.dataset_id)
        instrument = await session.get(ExchangeInstrument, job.instrument_id)
        exchange = job.exchange_code
        timeframe = dataset.timeframe
        cursor = job.cursor_ts or job.range_start
        range_end = job.range_end
        max_batches = job.max_batches_per_run

    circuit = registry.breaker(exchange)
    if circuit.is_open:
        # Not a claimable-now state: without a future not_before the job would
        # be re-claimed in a tight loop for the whole breaker cooldown.
        return await _finish_failure(session_factory, job_id, "circuit breaker open")
    adapter = registry.get(exchange)
    step = TIMEFRAME_SECONDS[timeframe]
    status = IngestStatus.PAUSED
    error = None

    try:
        for _ in range(max_batches):
            async with session_factory() as session:
                current = await session.get(IngestJob, job_id)
                if current.status == IngestStatus.CANCELLED.value:
                    return IngestStatus.CANCELLED

            now = datetime.now(UTC)
            end = range_end
            if adapter.capabilities.supports_historical_range and cursor:
                proposed = cursor + timedelta(seconds=step * adapter.capabilities.max_candles_per_request)
                end = min(proposed, range_end) if range_end else proposed
            elif not adapter.capabilities.supports_historical_range:
                end = None

            raw = await adapter.fetch_candles(instrument.symbol_external, timeframe, cursor, end)
            closed = drop_unclosed(dedupe_in_batch(raw, exchange), timeframe, now)

            if closed and response_clamped(
                len(raw),
                adapter.capabilities.max_candles_per_request,
                closed[0].ts,
                cursor,
                step,
            ):
                # Fail loudly instead of advancing the cursor over the hole
                # and reporting a fake COMPLETED (the silent 2y gap).
                skipped = int((closed[0].ts - cursor).total_seconds() // step)
                status = IngestStatus.FAILED
                error = (
                    f"response starts at {closed[0].ts.isoformat()} but "
                    f"{cursor.isoformat()} was requested ({skipped} bars skipped): "
                    "exchange appears to ignore `since` for this range"
                )
                break

            async with session_factory() as session:
                async with session.begin():
                    dataset = await session.get(MarketDataset, job.dataset_id)
                    written, duplicates, conflicts = await _write_candles(session, dataset, closed, job_id)
                    session.add(
                        IngestBatch(
                            job_id=job_id,
                            dataset_id=dataset.id,
                            requested_from=cursor,
                            requested_to=end,
                            received=len(raw),
                            stored=written,
                            duplicates=duplicates,
                            conflicts=conflicts,
                            response_digest=_digest_rows(closed),
                            engine_version=INGEST_ENGINE_VERSION,
                            first_ts=closed[0].ts if closed else None,
                            last_ts=closed[-1].ts if closed else None,
                        )
                    )
                    current = await session.get(IngestJob, job_id)
                    current.batches_done += 1
                    current.candles_written += written

                    bounded_past = end is not None and end < now - timedelta(seconds=step)
                    if closed:
                        next_cursor = closed[-1].ts + timedelta(seconds=step)
                    elif bounded_past:
                        next_cursor = end
                    else:
                        next_cursor = None

                    if next_cursor is None or (cursor is not None and next_cursor <= cursor):
                        status = IngestStatus.COMPLETED
                    else:
                        cursor = next_cursor
                        current.cursor_ts = cursor
                        if range_end and cursor >= range_end:
                            status = IngestStatus.COMPLETED
                    await refresh_dataset_stats(session, dataset)
            if status is IngestStatus.COMPLETED:
                break
        circuit.record_success()
    except ExchangeResponseInvalid as exc:
        # Malformed payload: retrying only stores garbage later (errors.py).
        status, error = IngestStatus.FAILED, exc.message
    except ExchangeUnavailable as exc:
        # Transport/rate-limit/HTTP-level trouble is transient by nature —
        # back off and retry instead of killing the job on its first batch.
        circuit.record_failure()
        return await _finish_failure(session_factory, job_id, exc.message)
    return await _finish(session_factory, job_id, status, error)
