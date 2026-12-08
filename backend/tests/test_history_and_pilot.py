"""Tests for the widened coin universe, the $50 pilot account, and history warmup.

Mocking boundary: no network at all. `queue_history_jobs` only writes
`ingest_jobs` rows; the `feed` worker is what calls the exchange, and it is not
exercised here.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot import history, watchlist
from app.cli import seed_paper_account
from app.core.constants import (
    DEFAULT_PAPER_INITIAL_BALANCE,
    IngestKind,
    IngestStatus,
)
from app.models.bot import WatchlistItem
from app.models.feed import ExchangeInstrument, IngestJob
from app.models.market import MarketDataset
from app.models.simulation import SimulationAccount, Wallet
from tests import factories


def test_coin_universe_is_much_larger_than_before() -> None:
    symbols = [coin.symbol for coin in watchlist.BASE_COINS]
    assert len(symbols) >= 100
    assert len(symbols) == len(set(symbols)), "duplicate symbols in the base universe"
    assert watchlist.DEFAULT_5_SYMBOLS == (
        "BTC/USDT",
        "ETH/USDT",
        "SOL/USDT",
        "BNB/USDT",
        "XRP/USDT",
    )
    # The legacy alias still resolves for older callers/tests.
    assert watchlist.BASE_20_COINS is watchlist.BASE_COINS
    assert watchlist.BASE_UNIVERSE_SIZE == len(symbols)


@pytest.mark.asyncio
async def test_seed_paper_account_gives_fifty_dollars_once(test_engine, monkeypatch) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    email = "owner-pilot@example.invalid"
    # seed_paper_account uses the module-level SessionFactory; point it at the test engine.
    monkeypatch.setattr("app.cli.SessionFactory", factory)
    monkeypatch.setenv("CTS_SEED_EMAIL", email)

    async with factory() as session:
        async with session.begin():
            owner = await factories.user(session, email=email)
        owner_id = owner.id

    await seed_paper_account()
    await seed_paper_account()  # idempotent: must not create a second account

    async with factory() as session:
        accounts = list(
            (
                await session.execute(
                    select(SimulationAccount).where(
                        SimulationAccount.user_id == owner_id,
                        SimulationAccount.environment == "paper",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(accounts) == 1
        assert accounts[0].initial_balance == DEFAULT_PAPER_INITIAL_BALANCE == Decimal("50")
        wallet = (
            await session.execute(select(Wallet).where(Wallet.account_id == accounts[0].id))
        ).scalar_one()
        assert wallet.available == Decimal("50")


@pytest.mark.asyncio
async def test_queue_history_jobs_creates_datasets_and_deep_backfills(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    async with factory() as session:
        async with session.begin():
            await factories.user(session, email="owner-history@example.invalid")
            for symbol, base in (("BTC/USDT", "BTC"), ("ETH/USDT", "ETH"), ("DOGE/USDT", "DOGE")):
                session.add(
                    ExchangeInstrument(
                        exchange_code="binance",
                        symbol_internal=symbol,
                        symbol_external=f"{base}USDT",
                        base_asset=base,
                        quote_asset="USDT",
                        tick_size=Decimal("0.01"),
                        qty_step=Decimal("0.0001"),
                        min_qty=Decimal("0.0001"),
                        min_notional=Decimal("5"),
                        is_tradable=True,
                    )
                )
        async with factory() as session:
            async with session.begin():
                items = []
                for order, symbol in enumerate(("BTC/USDT", "ETH/USDT", "DOGE/USDT"), start=1):
                    item = WatchlistItem(
                        symbol=symbol,
                        base_asset=symbol.split("/")[0],
                        quote_asset="USDT",
                        exchange_code="binance",
                        status="active",
                        is_default=order <= 2,
                        display_order=order,
                    )
                    session.add(item)
                    items.append(item)
                await session.flush()
                summary = await history.queue_history_summary(session, items, history_bars=1500, now=now)

        assert summary.queued == 3

    async with factory() as session:
        datasets = list((await session.execute(select(MarketDataset))).scalars().all())
        assert {row.symbol for row in datasets} == {"BTC/USDT", "ETH/USDT", "DOGE/USDT"}
        assert all(row.timeframe == "5m" for row in datasets)

        jobs = list((await session.execute(select(IngestJob))).scalars().all())
        backfills = [job for job in jobs if job.kind == IngestKind.BACKFILL.value]
        tails = [job for job in jobs if job.kind == IngestKind.TAIL.value]
        assert len(backfills) == 3 and len(tails) == 3
        for job in backfills:
            assert job.status == IngestStatus.PENDING.value
            # 1500 x 5m of history must be requested, not a single newest page.
            span = job.range_end - job.range_start
            assert span == timedelta(minutes=5 * 1500)
            assert job.cursor_ts == job.range_start
            assert job.max_batches_per_run >= 100

        # Re-queueing while a backfill is in flight must not duplicate work.
        async with factory() as session:
            async with session.begin():
                again = await history.queue_history_summary(
                    session,
                    list((await session.execute(select(WatchlistItem))).scalars().all()),
                    history_bars=1500,
                    now=now,
                )
        assert again.queued == 0
        assert again.already_warm == 3


@pytest.mark.asyncio
async def test_history_jobs_skip_symbols_without_synced_instrument(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin():
            await factories.user(session, email="owner-history2@example.invalid")
            item = WatchlistItem(
                symbol="ZZZ/USDT",
                base_asset="ZZZ",
                quote_asset="USDT",
                exchange_code="binance",
                status="active",
                is_default=False,
                display_order=1,
            )
            session.add(item)
            await session.flush()
            summary = await history.queue_history_summary(session, [item])
        assert summary.queued == 0
        assert summary.skipped == 1
