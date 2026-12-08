import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.constants import IngestKind, IngestStatus
from app.core.errors import ExchangeUnavailable
from app.models.feed import ExchangeInstrument, IngestJob
from app.models.market import MarketDataset
from app.services import ingest
from app.services.exchange import registry
from app.services.exchange.base import AdapterCapabilities
from app.services.ingest import next_bar_due
from tests import factories


def test_next_bar_due_is_after_boundary() -> None:
    now = datetime(
        2026,
        1,
        1,
        12,
        34,
        10,
        tzinfo=UTC,
    )
    due = next_bar_due("1m", now)
    assert due == datetime(
        2026,
        1,
        1,
        12,
        35,
        5,
        tzinfo=UTC,
    )


class _UnavailableAdapter:
    """Every fetch dies the way a geo-blocked exchange does (HTTP 451)."""

    capabilities = AdapterCapabilities(frozenset({"1h"}), 1000, True)

    async def fetch_candles(self, symbol_external, timeframe, start, end):
        raise ExchangeUnavailable("kraken", "status 451")


class _EmptyAdapter:
    """Cursor already at the head: no rows, historical range not supported."""

    capabilities = AdapterCapabilities(frozenset({"1h"}), 1000, False)

    async def fetch_candles(self, symbol_external, timeframe, start, end):
        return []


async def _seed_backfill_job(test_engine) -> uuid.UUID:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin():
            owner = await factories.user(session)
            instrument = ExchangeInstrument(
                exchange_code="kraken",
                symbol_internal="BTC/USDT",
                symbol_external="XBTUSDT",
                base_asset="BTC",
                quote_asset="USDT",
                tick_size=Decimal("0.01"),
                qty_step=Decimal("0.00001"),
                min_qty=Decimal("0.00001"),
                min_notional=Decimal("5"),
                is_tradable=True,
            )
            session.add(instrument)
            await session.flush()
            dataset = MarketDataset(
                user_id=owner.id,
                name=f"retry-{uuid.uuid4().hex[:6]}",
                exchange_code="kraken",
                symbol="BTC/USDT",
                base_asset="BTC",
                quote_asset="USDT",
                timeframe="1h",
                source="test",
                instrument_id=instrument.id,
                checksum="seed",
            )
            session.add(dataset)
            await session.flush()
            job = IngestJob(
                user_id=owner.id,
                kind=IngestKind.BACKFILL.value,
                exchange_code="kraken",
                instrument_id=instrument.id,
                dataset_id=dataset.id,
                status=IngestStatus.RUNNING.value,
                priority=10,
                range_start=datetime.now(UTC) - timedelta(days=730),
                cursor_ts=datetime.now(UTC) - timedelta(days=730),
                max_batches_per_run=5,
                not_before=datetime.now(UTC) - timedelta(minutes=1),
                claimed_by="test-worker",
                claimed_at=datetime.now(UTC),
            )
            session.add(job)
            await session.flush()
            return job.id


async def test_run_job_backs_off_on_transient_unavailable(test_engine, monkeypatch) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    job_id = await _seed_backfill_job(test_engine)
    monkeypatch.setattr(registry, "get", lambda _code: _UnavailableAdapter())

    status = await ingest.run_job(factory, job_id)

    # A single transient HTTP failure must NOT park the job FAILED — the
    # bootstrap one-shot guard would then refuse to ever re-enqueue it.
    assert status is IngestStatus.BACKING_OFF
    async with factory() as session:
        job = await session.get(IngestJob, job_id)
        assert job.status == IngestStatus.BACKING_OFF.value
        assert job.attempts == 1
        assert job.not_before > datetime.now(UTC)
        assert job.last_error is not None and "451" in job.last_error
        assert job.claimed_by is None


async def test_run_job_parks_failed_after_max_attempts(test_engine, monkeypatch) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    job_id = await _seed_backfill_job(test_engine)
    async with factory() as session:
        async with session.begin():
            job = await session.get(IngestJob, job_id)
            job.attempts = ingest.MAX_JOB_ATTEMPTS - 1
    monkeypatch.setattr(registry, "get", lambda _code: _UnavailableAdapter())

    status = await ingest.run_job(factory, job_id)

    assert status is IngestStatus.FAILED
    async with factory() as session:
        job = await session.get(IngestJob, job_id)
        assert job.status == IngestStatus.FAILED.value
        assert job.attempts == ingest.MAX_JOB_ATTEMPTS


async def test_successful_run_resets_the_retry_budget(test_engine, monkeypatch) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    job_id = await _seed_backfill_job(test_engine)
    async with factory() as session:
        async with session.begin():
            job = await session.get(IngestJob, job_id)
            job.attempts = 3
    monkeypatch.setattr(registry, "get", lambda _code: _EmptyAdapter())

    status = await ingest.run_job(factory, job_id)

    assert status is IngestStatus.COMPLETED
    async with factory() as session:
        job = await session.get(IngestJob, job_id)
        assert job.attempts == 0
