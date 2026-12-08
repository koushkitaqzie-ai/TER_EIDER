from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.constants import (
    FINALITY_BARS,
    RECONCILE_LOOKBACK_BARS,
    RECONCILE_QUARANTINE_RATIO,
    TIMEFRAME_SECONDS,
    DatasetStatus,
)
from app.models.feed import DataConflict, ReconciliationRun
from app.models.market import MarketCandle, MarketDataset
from app.services.exchange import registry
from app.services.exchange.base import dedupe_in_batch, drop_unclosed


async def reconcile_dataset(
    session,
    dataset: MarketDataset,
    instrument,
    lookback_bars: int = RECONCILE_LOOKBACK_BARS,
) -> ReconciliationRun:
    started = datetime.now(UTC)
    run = ReconciliationRun(
        dataset_id=dataset.id,
        status="running",
        action="none",
        lookback_bars=lookback_bars,
        started_at=started,
    )
    session.add(run)
    await session.flush()

    rows = list(
        (
            await session.execute(
                select(MarketCandle)
                .where(MarketCandle.dataset_id == dataset.id)
                .order_by(MarketCandle.ts.desc())
                .limit(lookback_bars + FINALITY_BARS)
            )
        )
        .scalars()
        .all()
    )
    rows.reverse()
    if not rows:
        run.status, run.finished_at = "completed", datetime.now(UTC)
        return run

    step = TIMEFRAME_SECONDS[dataset.timeframe]
    cutoff = datetime.now(UTC) - timedelta(seconds=step * FINALITY_BARS)
    settled = [row for row in rows if row.ts < cutoff]
    if not settled:
        run.status, run.finished_at = "completed", datetime.now(UTC)
        return run

    adapter = registry.get(instrument.exchange_code)
    raw = await adapter.fetch_candles(
        instrument.symbol_external,
        dataset.timeframe,
        settled[0].ts,
        settled[-1].ts + timedelta(seconds=step),
    )
    fetched = {
        row.ts: row
        for row in drop_unclosed(
            dedupe_in_batch(raw, instrument.exchange_code),
            dataset.timeframe,
            datetime.now(UTC),
        )
        if row.ts < cutoff
    }
    mismatched = 0
    missing = 0
    for stored in settled:
        received = fetched.get(stored.ts)
        if received is None:
            missing += 1
            continue
        old = (stored.open, stored.high, stored.low, stored.close, stored.volume)
        new = (received.open, received.high, received.low, received.close, received.volume)
        if old != new:
            mismatched += 1
            session.add(
                DataConflict(
                    dataset_id=dataset.id,
                    job_id=None,
                    ts=stored.ts,
                    resolution="reconciliation_kept_stored_value",
                    stored={
                        "open": str(stored.open),
                        "high": str(stored.high),
                        "low": str(stored.low),
                        "close": str(stored.close),
                        "volume": str(stored.volume),
                    },
                    received={
                        "open": str(received.open),
                        "high": str(received.high),
                        "low": str(received.low),
                        "close": str(received.close),
                        "volume": str(received.volume),
                    },
                )
            )

    run.checked = len(settled)
    run.missing = missing
    run.mismatched = mismatched
    ratio = Decimal(missing + mismatched) / Decimal(max(len(settled), 1))
    if ratio > Decimal(RECONCILE_QUARANTINE_RATIO):
        dataset.status = DatasetStatus.QUARANTINED.value
        run.action = "quarantined"
    run.status = "completed"
    run.finished_at = datetime.now(UTC)
    return run
