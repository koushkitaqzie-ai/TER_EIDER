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
        assert jobs[0].exchange_code == "binance"
        assert jobs[0].status == IngestStatus.PENDING.value


async def test_bootstrap_creates_dataset_backfill_and_tail_idempotently(test_engine) -> None:
    factory = await _seed_owner_and_watchlist(test_engine)
    async with factory() as session:
        session.add(
            ExchangeInstrument(
                exchange_code="binance",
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
    assert stats["datasets"] == 1
    assert stats["backfills"] == 1
    assert stats["tails"] == 1
    assert stats["sync_jobs"] == 1  # the other default symbols still need instruments

    again = await marketdata_bootstrap.ensure_watchlist_market_data(factory)
    assert again["datasets"] == 0
    assert again["backfills"] == 0
    assert again["tails"] == 0

    async with factory() as session:
        dataset = (await session.execute(select(MarketDataset))).scalar_one()
        assert dataset.timeframe == "1h"
        assert dataset.name == "wl-btc-usdt-1h"
        backfill = (
            await session.execute(select(IngestJob).where(IngestJob.kind == IngestKind.BACKFILL.value))
        ).scalar_one()
        assert backfill.dataset_id == dataset.id
        assert backfill.instrument_id is not None
        assert backfill.range_start is not None
        # The initial history must reach two years into the past.
        age = datetime.now(UTC) - backfill.range_start
        assert age >= timedelta(days=730) - timedelta(hours=1)
        assert backfill.cursor_ts is not None
        assert backfill.max_batches_per_run >= 36  # one claim covers all ~2y
        tail = (
            await session.execute(select(IngestJob).where(IngestJob.kind == IngestKind.TAIL.value))
        ).scalar_one()
        assert tail.dataset_id == dataset.id
        assert tail.status == IngestStatus.PENDING.value


async def test_bootstrap_skips_backfill_when_history_is_deep(test_engine) -> None:
    factory = await _seed_owner_and_watchlist(test_engine)
    async with factory() as session:
        owner = (await session.execute(select(User).limit(1))).scalar_one()
        instrument = ExchangeInstrument(
            exchange_code="binance",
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
                exchange_code="binance",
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

    assert stats["datasets"] == 0
    assert stats["backfills"] == 0  # the full two-year history is already there
    assert stats["tails"] == 1  # but the series still needs a live tail


async def test_bootstrap_backfills_datasets_linked_to_active_plans(test_engine) -> None:
    factory = await _seed_owner_and_watchlist(test_engine)
    async with factory() as session:
        owner = (await session.execute(select(User).limit(1))).scalar_one()
        account = await factories.account(session, owner, environment=Environment.PAPER.value)
        sim_instrument = await factories.instrument(session, account)
        instrument = ExchangeInstrument(
            exchange_code="binance",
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
            exchange_code="binance",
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
        assert backfill.exchange_code == "binance"
        assert backfill.max_batches_per_run >= 1
