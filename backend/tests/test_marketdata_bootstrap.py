"""Watchlist market-data bootstrap: the feed role must self-heal its datasets.

The PAPER live workflow runs workers only (no API), so datasets and ingest
jobs cannot be created through the frontend — `marketdata_bootstrap` has to
enqueue everything a 5-minute scan needs, idempotently.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot.watchlist import ensure_default_watchlist
from app.core.constants import Environment, IngestKind, IngestStatus, PlanStatus
from app.models.account import User
from app.models.feed import ExchangeInstrument, IngestJob
from app.models.live import PaperPlan, PaperPlanLeg
from app.models.market import MarketDataset
from app.models.portfolio import PortfolioPolicy
from app.services import marketdata_bootstrap
from tests import factories


def _factory(test_engine):
    return async_sessionmaker(test_engine, expire_on_commit=False)


async def _seed_owner_and_watchlist(test_engine):
    factory = _factory(test_engine)
    async with factory() as session:
        await factories.user(session)
        await ensure_default_watchlist(session)
        await session.commit()
    return factory


async def test_bootstrap_creates_missing_owner(test_engine) -> None:
    factory = _factory(test_engine)

    stats = await marketdata_bootstrap.ensure_watchlist_market_data(factory)

    # A worker-only deployment never runs `make seed`: the feed role has to
    # create the owner itself or wallets/datasets can never come to life.
    assert stats["owner_created"] == 1
    assert stats["items"] == 0  # no watchlist yet either
    assert stats["sync_jobs"] == 0
    async with factory() as session:
        owner = (await session.execute(select(User))).scalar_one()
        assert owner.role == "owner"
        assert owner.is_active is True
        assert owner.email == marketdata_bootstrap._OWNER_EMAIL
        assert (await session.execute(select(IngestJob))).first() is None

    again = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    assert again["owner_created"] == 0  # idempotent


async def test_bootstrap_enqueues_a_single_instrument_sync(test_engine) -> None:
    factory = await _seed_owner_and_watchlist(test_engine)

    stats = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    assert stats["items"] == 5
    assert stats["sync_jobs"] == 1  # every default item lives on binance
    assert stats["datasets"] == 0  # instruments are not synced yet

    again = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    assert again["sync_jobs"] == 0  # an active sync job already exists

    async with factory() as session:
        jobs = list((await session.execute(select(IngestJob))).scalars())
        assert len(jobs) == 1
        assert jobs[0].kind == IngestKind.INSTRUMENT_SYNC.value
        assert jobs[0].exchange_code == "kraken"
        assert jobs[0].status == IngestStatus.PENDING.value


async def test_bootstrap_creates_dataset_backfill_and_tail_idempotently(test_engine) -> None:
    factory = await _seed_owner_and_watchlist(test_engine)
    async with factory() as session:
        session.add(
            ExchangeInstrument(
                exchange_code="kraken",
                symbol_internal="BTC/USDT",
                symbol_external="BTCUSDT",
                base_asset="BTC",
                quote_asset="USDT",
                tick_size=Decimal("0.01"),
                qty_step=Decimal("0.00001"),
                min_qty=Decimal("0.00001"),
                min_notional=Decimal("5"),
                is_tradable=True,
            )
        )
        await session.commit()

    stats = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    # every watchlist series gets a 1h dataset AND a deep 1d twin (Issue #33)
    assert stats["datasets"] == 2
    assert stats["backfills"] == 2
    assert stats["tails"] == 2
    assert stats["sync_jobs"] == 1  # the other default symbols still need instruments

    again = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    assert again["datasets"] == 0
    assert again["backfills"] == 0
    assert again["tails"] == 0

    async with factory() as session:
        dataset = (
            await session.execute(select(MarketDataset).where(MarketDataset.timeframe == "1h"))
        ).scalar_one()
        assert dataset.name == "wl-btc-usdt-1h"
        daily = (
            await session.execute(select(MarketDataset).where(MarketDataset.timeframe == "1d"))
        ).scalar_one()
        assert daily.name == "wl-btc-usdt-1d"
        backfill = (
            await session.execute(
                select(IngestJob).where(
                    IngestJob.kind == IngestKind.BACKFILL.value,
                    IngestJob.dataset_id == dataset.id,
                )
            )
        ).scalar_one()
        assert backfill.instrument_id is not None
        assert backfill.range_start is not None
        # The deep range sits inside kraken's servable window: two years
        # capped at the single-request maximum (Issue #33 clamp).
        target = marketdata_bootstrap.target_backfill_bars("kraken", "1h")
        age = datetime.now(UTC) - backfill.range_start
        assert abs(age - timedelta(hours=target)) < timedelta(hours=2)
        assert age < timedelta(days=31)
        assert backfill.cursor_ts is not None
        assert backfill.max_batches_per_run >= 36
        daily_backfill = (
            await session.execute(
                select(IngestJob).where(
                    IngestJob.kind == IngestKind.BACKFILL.value,
                    IngestJob.dataset_id == daily.id,
                )
            )
        ).scalar_one()
        daily_target = marketdata_bootstrap.target_backfill_bars("kraken", "1d")
        daily_age = datetime.now(UTC) - daily_backfill.range_start
        assert abs(daily_age - timedelta(days=daily_target)) < timedelta(hours=2)
        tail = (
            await session.execute(
                select(IngestJob).where(
                    IngestJob.kind == IngestKind.TAIL.value,
                    IngestJob.dataset_id == dataset.id,
                )
            )
        ).scalar_one()
        assert tail.status == IngestStatus.PENDING.value


async def test_bootstrap_skips_backfill_when_history_is_deep(test_engine) -> None:
    factory = await _seed_owner_and_watchlist(test_engine)
    async with factory() as session:
        owner = (await session.execute(select(User).limit(1))).scalar_one()
        instrument = ExchangeInstrument(
            exchange_code="kraken",
            symbol_internal="BTC/USDT",
            symbol_external="BTCUSDT",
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
        session.add(
            MarketDataset(
                user_id=owner.id,
                name="wl-btc-usdt-1h",
                exchange_code="kraken",
                symbol="BTC/USDT",
                base_asset="BTC",
                quote_asset="USDT",
                timeframe="1h",
                source="binance:public",
                instrument_id=instrument.id,
                checksum="seeded",
                row_count=marketdata_bootstrap.BACKFILL_BARS,
            )
        )
        await session.commit()

    stats = await marketdata_bootstrap.ensure_watchlist_market_data(factory)

    # the seeded 1h series is deep enough -> no 1h jobs; the fresh 1d twin
    # still needs its dataset, deep backfill, and tail.
    assert stats["datasets"] == 1
    assert stats["backfills"] == 1
    assert stats["tails"] == 2


async def test_bootstrap_backfills_datasets_linked_to_active_plans(test_engine) -> None:
    factory = await _seed_owner_and_watchlist(test_engine)
    async with factory() as session:
        owner = (await session.execute(select(User).limit(1))).scalar_one()
        account = await factories.account(session, owner, environment=Environment.PAPER.value)
        sim_instrument = await factories.instrument(session, account)
        instrument = ExchangeInstrument(
            exchange_code="kraken",
            symbol_internal="ADA/USDT",
            symbol_external="ADAUSDT",
            base_asset="ADA",
            quote_asset="USDT",
            tick_size=Decimal("0.0001"),
            qty_step=Decimal("0.01"),
            min_qty=Decimal("1"),
            min_notional=Decimal("5"),
            is_tradable=True,
        )
        session.add(instrument)
        await session.flush()
        dataset = MarketDataset(
            user_id=owner.id,
            name="plan-dataset",
            exchange_code="kraken",
            symbol="ADA/USDT",
            base_asset="ADA",
            quote_asset="USDT",
            timeframe="1h",
            source="api",
            instrument_id=instrument.id,
            checksum="seeded",
        )
        session.add(dataset)
        policy = PortfolioPolicy(user_id=owner.id, name="boot-policy")
        session.add(policy)
        await session.flush()
        plan = PaperPlan(
            user_id=owner.id,
            account_id=account.id,
            policy_id=policy.id,
            name="boot-plan",
            timeframe="1h",
            hypothesis="bootstrap plan-linked datasets",
            stop_loss_pct=Decimal("3"),
            risk_per_trade_pct=Decimal("1"),
            status=PlanStatus.DRAFT.value,
        )
        session.add(plan)
        await session.flush()
        session.add(
            PaperPlanLeg(
                plan_id=plan.id,
                dataset_id=dataset.id,
                instrument_id=sim_instrument.id,
                symbol="ADA/USDT",
                strategy_code="trend_sma_cross",
                strategy_version="1.0.0",
                params={"fast": 20, "slow": 50},
                horizon="mid",
                spread_bps=Decimal("5"),
            )
        )
        await session.commit()

    stats = await marketdata_bootstrap.ensure_watchlist_market_data(factory)

    # ADA is not in the default watchlist; only the plan-linked pass can help.
    assert stats["backfills"] == 1
    assert stats["tails"] == 1
    async with factory() as session:
        backfill = (
            await session.execute(select(IngestJob).where(IngestJob.kind == IngestKind.BACKFILL.value))
        ).scalar_one()
        assert backfill.exchange_code == "kraken"
        assert backfill.max_batches_per_run >= 1


async def test_bootstrap_does_not_churn_a_completed_sync(test_engine) -> None:
    """After the first successful sync the guard must not insert a new job
    on every 60s pass (it used to — one row per pass, forever)."""
    factory = await _seed_owner_and_watchlist(test_engine)
    async with factory() as session:
        async with session.begin():
            owner = (await session.execute(select(User).limit(1))).scalar_one()
            session.add(
                IngestJob(
                    user_id=owner.id,
                    kind=IngestKind.INSTRUMENT_SYNC.value,
                    exchange_code="kraken",
                    status=IngestStatus.COMPLETED.value,
                    priority=1,
                    not_before=datetime.now(UTC) - timedelta(hours=1),
                )
            )

    stats = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    assert stats["sync_jobs"] == 0  # fresh completed row -> nothing to do

    again = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    assert again["sync_jobs"] == 0

    async with factory() as session:
        jobs = list((await session.execute(select(IngestJob))).scalars())
        assert len(jobs) == 1  # still exactly one row — no per-pass churn


async def test_bootstrap_revives_failed_jobs_in_place(test_engine) -> None:
    """FAILED jobs are re-armed, never duplicated (unbounded churn fix)."""
    factory = await _seed_owner_and_watchlist(test_engine)
    now = datetime.now(UTC)
    async with factory() as session:
        async with session.begin():
            owner = (await session.execute(select(User).limit(1))).scalar_one()
            session.add(
                IngestJob(
                    user_id=owner.id,
                    kind=IngestKind.INSTRUMENT_SYNC.value,
                    exchange_code="kraken",
                    status=IngestStatus.FAILED.value,
                    priority=1,
                    attempts=5,
                    not_before=now - timedelta(hours=2),
                )
            )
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
                name="wl-btc-usdt-1h",
                exchange_code="kraken",
                symbol="BTC/USDT",
                base_asset="BTC",
                quote_asset="USDT",
                timeframe="1h",
                source="kraken:public",
                instrument_id=instrument.id,
                checksum="seed",
            )
            session.add(dataset)
            await session.flush()
            target = marketdata_bootstrap.target_backfill_bars("kraken", "1h")
            deep_start = now - timedelta(seconds=3600 * target)
            session.add(
                IngestJob(
                    user_id=owner.id,
                    kind=IngestKind.BACKFILL.value,
                    exchange_code="kraken",
                    instrument_id=instrument.id,
                    dataset_id=dataset.id,
                    status=IngestStatus.FAILED.value,
                    attempts=5,
                    range_start=deep_start,
                    cursor_ts=deep_start,
                    not_before=now - timedelta(days=1),
                )
            )
            session.add(
                IngestJob(
                    user_id=owner.id,
                    kind=IngestKind.TAIL.value,
                    exchange_code="kraken",
                    instrument_id=instrument.id,
                    dataset_id=dataset.id,
                    status=IngestStatus.FAILED.value,
                    attempts=5,
                    not_before=now - timedelta(days=1),
                )
            )

    stats = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    assert stats["sync_jobs"] == 1  # revived (counted), not re-inserted
    # 1h failed jobs revived + fresh 1d twin backfill/tail enqueued
    assert stats["backfills"] == 2
    assert stats["tails"] == 2

    async with factory() as session:
        jobs = list((await session.execute(select(IngestJob))).scalars())
        # 2 revived 1h rows + 1 sync + 2 new 1d rows
        assert len(jobs) == 5  # one row per slot — no duplicates
        for job in jobs:
            assert job.status == IngestStatus.PENDING.value
            assert job.attempts == 0
            assert job.not_before <= datetime.now(UTC)
