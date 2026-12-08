import asyncio
import logging
import os
import signal
import socket
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update

from app.core.constants import (
    INGEST_CLAIM_TTL_SECONDS,
    IngestKind,
    IngestStatus,
    PlanStatus,
)
from app.core.errors import DomainError, EgressPolicyViolation
from app.db.session import SessionFactory
from app.models.bot import WatchlistItem
from app.models.feed import ExchangeInstrument, IngestJob
from app.models.live import PaperPlan, PaperPlanLeg
from app.models.market import MarketDataset
from app.services import ingest, marketdata_bootstrap, quotes, reconcile
from app.services.exchange import registry

log = logging.getLogger("cts.feed")
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
IDLE_SECONDS = 2
BOOTSTRAP_INTERVAL_SECONDS = 60
FORBIDDEN_ENV_PREFIXES = (
    "VAULT_",
    "AWS_SECRET",
    "AWS_ACCESS",
    "CTS_EXCHANGE_KEY",
    "CTS_API_KEY",
)
_stop = asyncio.Event()


def _require_role() -> None:
    if os.environ.get("CTS_ROLE") != "feed":
        raise SystemExit("feed_worker requires CTS_ROLE=feed")
    offenders = sorted(name for name in os.environ if name.upper().startswith(FORBIDDEN_ENV_PREFIXES))
    if offenders:
        raise SystemExit(f"feed_worker must not receive exchange or secret-store credentials: {offenders}")


async def _claim_job():
    async with SessionFactory() as session:
        async with session.begin():
            stale = datetime.now(UTC) - timedelta(seconds=INGEST_CLAIM_TTL_SECONDS)
            job = (
                await session.execute(
                    select(IngestJob)
                    .where(
                        IngestJob.not_before <= datetime.now(UTC),
                        or_(
                            IngestJob.status.in_(
                                [
                                    IngestStatus.PENDING.value,
                                    IngestStatus.PAUSED.value,
                                    IngestStatus.BACKING_OFF.value,
                                ]
                            ),
                            (
                                (IngestJob.status == IngestStatus.RUNNING.value)
                                & (IngestJob.claimed_at < stale)
                            ),
                        ),
                    )
                    .order_by(IngestJob.priority, IngestJob.created_at)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if job is None:
                return None
            job.status = IngestStatus.RUNNING.value
            job.claimed_by = WORKER_ID
            job.claimed_at = datetime.now(UTC)
            job.started_at = job.started_at or datetime.now(UTC)
            return (
                job.id,
                job.kind,
                job.exchange_code,
                job.dataset_id,
                job.instrument_id,
                job.attempts,
            )


async def _heartbeat(job_id, stop):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=INGEST_CLAIM_TTL_SECONDS / 3)
        except TimeoutError:
            async with SessionFactory() as session:
                async with session.begin():
                    await session.execute(
                        update(IngestJob)
                        .where(
                            IngestJob.id == job_id,
                            IngestJob.claimed_by == WORKER_ID,
                        )
                        .values(claimed_at=datetime.now(UTC))
                    )


async def _set_job(job_id, **values):
    async with SessionFactory() as session:
        async with session.begin():
            await session.execute(update(IngestJob).where(IngestJob.id == job_id).values(**values))


async def _sync_instruments(exchange_code, job_id):
    infos = await registry.get(exchange_code).fetch_instruments()
    async with SessionFactory() as session:
        async with session.begin():
            existing = {
                row.symbol_external: row
                for row in (
                    await session.execute(
                        select(ExchangeInstrument).where(ExchangeInstrument.exchange_code == exchange_code)
                    )
                )
                .scalars()
                .all()
            }
            for info in infos:
                row = existing.get(info.symbol_external)
                if row is None:
                    session.add(
                        ExchangeInstrument(
                            exchange_code=exchange_code,
                            **info.__dict__,
                        )
                    )
                else:
                    for field, value in info.__dict__.items():
                        setattr(row, field, value)
            job = await session.get(IngestJob, job_id)
            job.status = IngestStatus.COMPLETED.value
            job.note = f"{len(infos)} instruments"
            job.claimed_by = None
            job.claimed_at = None
            job.finished_at = datetime.now(UTC)


async def _process_one() -> bool:
    claimed = await _claim_job()
    if claimed is None:
        return False
    job_id, kind, exchange, dataset_id, instrument_id, attempts = claimed
    heartbeat_stop = asyncio.Event()
    heartbeat = asyncio.create_task(_heartbeat(job_id, heartbeat_stop))
    try:
        if kind == IngestKind.INSTRUMENT_SYNC.value:
            await _sync_instruments(exchange, job_id)
        elif kind in (IngestKind.BACKFILL.value, IngestKind.TAIL.value):
            result = await ingest.run_job(SessionFactory, job_id)
            if kind == IngestKind.TAIL.value and result is IngestStatus.COMPLETED:
                async with SessionFactory() as session:
                    dataset = await session.get(MarketDataset, dataset_id)
                if dataset is not None:
                    await _set_job(
                        job_id,
                        status=IngestStatus.PENDING.value,
                        not_before=ingest.next_bar_due(dataset.timeframe),
                        finished_at=None,
                    )
        elif kind == IngestKind.RECONCILE.value:
            async with SessionFactory() as session:
                async with session.begin():
                    dataset = await session.get(MarketDataset, dataset_id)
                    instrument = await session.get(ExchangeInstrument, instrument_id)
                    if dataset is None or instrument is None:
                        raise ValueError("dataset or instrument missing for reconcile job")
                    run = await reconcile.reconcile_dataset(session, dataset, instrument)
                    job = await session.get(IngestJob, job_id)
                    if job is not None:
                        job.status = IngestStatus.PENDING.value
                        job.not_before = datetime.now(UTC) + timedelta(hours=1)
                        job.note = f"checked={run.checked} missing={run.missing} mismatched={run.mismatched}"
                        job.claimed_by = None
                        job.claimed_at = None
    except EgressPolicyViolation:
        log.critical("egress policy violation in job %s", job_id)
        raise
    except DomainError as exc:
        attempts += 1
        values = {
            "attempts": attempts,
            "last_error": exc.message[:512],
            "claimed_by": None,
            "claimed_at": None,
        }
        if attempts < ingest.MAX_JOB_ATTEMPTS:
            values |= {
                "status": IngestStatus.PENDING.value,
                "not_before": datetime.now(UTC) + timedelta(minutes=2**attempts),
            }
        else:
            values["status"] = IngestStatus.FAILED.value
        await _set_job(job_id, **values)
    finally:
        heartbeat_stop.set()
        await heartbeat
    return True


async def _refresh_quotes(last_run):
    async with SessionFactory() as session:
        rows = list(
            (
                await session.execute(
                    select(ExchangeInstrument)
                    .join(MarketDataset, MarketDataset.instrument_id == ExchangeInstrument.id)
                    .join(PaperPlanLeg, PaperPlanLeg.dataset_id == MarketDataset.id)
                    .join(PaperPlan, PaperPlan.id == PaperPlanLeg.plan_id)
                    .where(PaperPlan.status == PlanStatus.RUNNING.value)
                    .distinct()
                )
            )
            .scalars()
            .all()
        )

        # Watchlist symbols get live prices too, so the 5-minute scan report
        # shows fresh quotes instead of falling back to candle closes (and a
        # leftover stale quote can never block a signal).
        seen_ids = {row.id for row in rows}
        watchlist_instruments = list(
            (
                await session.execute(
                    select(ExchangeInstrument)
                    .join(
                        WatchlistItem,
                        (WatchlistItem.symbol == ExchangeInstrument.symbol_internal)
                        & (WatchlistItem.exchange_code == ExchangeInstrument.exchange_code),
                    )
                    .where(WatchlistItem.status == "active")
                )
            )
            .scalars()
            .all()
        )
        rows.extend(row for row in watchlist_instruments if row.id not in seen_ids)

    grouped: dict[str, list[ExchangeInstrument]] = {}
    for row in rows:
        grouped.setdefault(row.exchange_code, []).append(row)
    now = datetime.now(UTC)
    for exchange, instruments in grouped.items():
        previous = last_run.get(exchange, datetime.min.replace(tzinfo=UTC))
        if (now - previous).total_seconds() < registry.QUOTE_INTERVAL_SECONDS[exchange]:
            continue
        if registry.breaker(exchange).is_open:
            continue
        try:
            adapter = registry.get(exchange)
            ticks = await adapter.fetch_quotes([row.symbol_external for row in instruments])
            mapping = {row.symbol_external: row.symbol_internal for row in instruments}
            async with SessionFactory() as session:
                async with session.begin():
                    for tick in ticks:
                        internal = mapping.get(tick.symbol_external)
                        if internal:
                            await quotes.store(session, exchange, internal, tick.bid, tick.ask, tick.as_of)
            registry.breaker(exchange).record_success()
        except DomainError as exc:
            registry.breaker(exchange).record_failure()
            log.warning("quote refresh failed for %s: %s", exchange, exc.message)
        last_run[exchange] = now


async def main() -> None:
    _require_role()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _stop.set)
    await registry.warm_up()
    last_quotes: dict[str, datetime] = {}
    last_bootstrap = datetime.min.replace(tzinfo=UTC)
    try:
        while not _stop.is_set():
            worked = await _process_one()

            now = datetime.now(UTC)
            if (now - last_bootstrap).total_seconds() >= BOOTSTRAP_INTERVAL_SECONDS:
                last_bootstrap = now
                try:
                    stats = await marketdata_bootstrap.ensure_watchlist_market_data(SessionFactory)
                    if (
                        stats["owner_created"]
                        or stats["sync_jobs"]
                        or stats["datasets"]
                        or stats["backfills"]
                        or stats["tails"]
                    ):
                        log.info("market-data bootstrap enqueued: %s", stats)
                except Exception:
                    log.exception("market-data bootstrap failed")

            await _refresh_quotes(last_quotes)
            if not worked:
                try:
                    await asyncio.wait_for(_stop.wait(), timeout=IDLE_SECONDS)
                except TimeoutError:
                    pass
    finally:
        await registry.close_all()


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("CTS_LOG_LEVEL", "INFO"))
    asyncio.run(main())
