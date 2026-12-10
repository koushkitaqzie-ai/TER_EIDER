"""Exit ownership + entry-bar guard — the 14-second ATOM/USDT incident class.

All PAPER plans share one per-owner account, so plan B's cycle sees plan A's
just-opened position. On 2026-12-10 plan A (mid) bought ATOM/USDT and 14
seconds later plan B (short) strategy-exited that position while evaluating
the VERY bar whose close produced the entry. These tests pin the fix:

1. every order is stamped with the submitting plan (attribution),
2. strategy exits are blocked for non-owners ('not_owner') and on the entry
   bar ('entry_bar') — including legacy entries without plan attribution,
3. the hard stop still closes the position from ANY evaluator (a valid
   price condition must never be broken by the guard).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import tests.factories as factories
from app.core.constants import Environment, OrderSide, PlanStatus
from app.models.feed import LiveQuote
from app.models.live import PaperPlan, PaperPlanLeg
from app.models.market import MarketCandle, MarketDataset
from app.models.portfolio import PortfolioPolicy, StrategyCalibration
from app.models.simulation import DecisionRecord, Order
from app.services import live_loop, positions

TREND_PARAMS = {"fast": 20, "slow": 50}
MEANREV_PARAMS = {"period": 30, "enter_z": "-3.0", "exit_z": "-0.25"}


# --- Pure guard matrix -------------------------------------------------------


def test_strategy_exit_block_matrix() -> None:
    fill = datetime(2026, 12, 10, 18, 1, 45, tzinfo=UTC)
    entry_bar = datetime(2026, 12, 10, 17, 0, tzinfo=UTC)
    owner = uuid.uuid4()
    other = uuid.uuid4()

    # Another plan's position -> blocked, whoever evaluates it.
    assert (
        positions.strategy_exit_block(
            entry_fill_ts=fill,
            entry_plan_id=other,
            current_plan_id=owner,
            entry_bar_ts=entry_bar,
            evaluation_bar_ts=entry_bar,
        )
        == "not_owner"
    )
    # Owner evaluating the entry bar itself -> same data cannot open AND close.
    assert (
        positions.strategy_exit_block(
            entry_fill_ts=fill,
            entry_plan_id=owner,
            current_plan_id=owner,
            entry_bar_ts=entry_bar,
            evaluation_bar_ts=entry_bar,
        )
        == "entry_bar"
    )
    # Legacy entry (no plan attribution) on the entry bar -> still caught.
    assert (
        positions.strategy_exit_block(
            entry_fill_ts=fill,
            entry_plan_id=None,
            current_plan_id=owner,
            entry_bar_ts=entry_bar,
            evaluation_bar_ts=entry_bar,
        )
        == "entry_bar"
    )
    # Owner on a later bar -> allowed (the valid strategy exit path).
    assert (
        positions.strategy_exit_block(
            entry_fill_ts=fill,
            entry_plan_id=owner,
            current_plan_id=owner,
            entry_bar_ts=entry_bar,
            evaluation_bar_ts=entry_bar + timedelta(hours=1),
        )
        is None
    )
    # No entry information at all -> fail open (never trap a position).
    assert (
        positions.strategy_exit_block(
            entry_fill_ts=None,
            entry_plan_id=None,
            current_plan_id=owner,
            entry_bar_ts=None,
            evaluation_bar_ts=entry_bar,
        )
        is None
    )


# --- Behavioral: full run_cycle on a shared account --------------------------


async def _seed(db, *, bar1: datetime):
    """Shared-account fixture: plan A (trend/mid) + plan B (meanrev/short),
    both holding a BTC/USDT leg, dataset crafted so the entry bar's close
    produces a trend cross-UP (A enters) while mean-reversion z is way above
    its exit threshold (B WOULD exit if unguarded)."""
    owner = await factories.user(db, f"exit-{uuid.uuid4().hex[:6]}@example.test")
    acc = await factories.account(db, owner, environment=Environment.PAPER.value)
    inst = await factories.instrument(db, acc)
    policy = PortfolioPolicy(user_id=owner.id, name="exit-policy")
    db.add(policy)
    await db.flush()

    first = bar1 - timedelta(hours=249)
    ds = MarketDataset(
        user_id=owner.id,
        name=f"exit-ds-{uuid.uuid4().hex[:6]}",
        exchange_code="binance",
        symbol="BTC/USDT",
        base_asset="BTC",
        quote_asset="USDT",
        timeframe="1h",
        source="test",
        checksum="exit-checksum",
        row_count=250,
        first_ts=first,
        last_ts=bar1,
    )
    db.add(ds)
    await db.flush()
    flat = Decimal("100")
    for index in range(249):
        ts = first + timedelta(hours=index)
        db.add(
            MarketCandle(
                dataset_id=ds.id,
                ts=ts,
                open=flat,
                high=flat + Decimal("1"),
                low=flat - Decimal("1"),
                close=flat,
                volume=Decimal("1000"),
            )
        )
    # Entry bar: one up-close => trend fast/slow cross-UP on this close.
    db.add(
        MarketCandle(
            dataset_id=ds.id,
            ts=bar1,
            open=flat,
            high=flat + Decimal("2"),
            low=flat - Decimal("1"),
            close=flat + Decimal("1"),
            volume=Decimal("1000"),
        )
    )
    await db.flush()

    real_now = datetime.now(UTC)
    for code, version, params in (
        ("trend_sma_cross", "1.0.0", TREND_PARAMS),
        ("mean_reversion_zscore", "1.0.0", MEANREV_PARAMS),
    ):
        db.add(
            StrategyCalibration(
                user_id=owner.id,
                dataset_id=ds.id,
                symbol="BTC/USDT",
                strategy_code=code,
                strategy_version=version,
                params=params,
                calibrated_through=real_now,
                data_checksum="exit-checksum",
                trade_count=50,
                avg_trade_return_pct=Decimal("2"),
                avg_bars_held=Decimal("5"),
                is_stale=False,
            )
        )

    plan_a = PaperPlan(
        user_id=owner.id,
        account_id=acc.id,
        policy_id=policy.id,
        name="owner-plan",
        timeframe="1h",
        hypothesis="exit ownership test",
        stop_loss_pct=Decimal("3"),
        risk_per_trade_pct=Decimal("1"),
        status=PlanStatus.RUNNING.value,
    )
    plan_b = PaperPlan(
        user_id=owner.id,
        account_id=acc.id,
        policy_id=policy.id,
        name="other-plan",
        timeframe="1h",
        hypothesis="exit ownership test",
        stop_loss_pct=Decimal("3"),
        risk_per_trade_pct=Decimal("1"),
        status=PlanStatus.RUNNING.value,
    )
    db.add_all([plan_a, plan_b])
    await db.flush()
    db.add(
        PaperPlanLeg(
            plan_id=plan_a.id,
            dataset_id=ds.id,
            instrument_id=inst.id,
            symbol="BTC/USDT",
            strategy_code="trend_sma_cross",
            strategy_version="1.0.0",
            params=dict(TREND_PARAMS),
            horizon="mid",
            spread_bps=Decimal("5"),
        )
    )
    db.add(
        PaperPlanLeg(
            plan_id=plan_b.id,
            dataset_id=ds.id,
            instrument_id=inst.id,
            symbol="BTC/USDT",
            strategy_code="mean_reversion_zscore",
            strategy_version="1.0.0",
            params=dict(MEANREV_PARAMS),
            horizon="short",
            spread_bps=Decimal("5"),
        )
    )
    db.add(
        LiveQuote(
            exchange_code="binance",
            symbol_internal="BTC/USDT",
            bid=Decimal("99.99"),
            ask=Decimal("100.01"),
            mid=Decimal("100.00"),
            as_of=real_now,
        )
    )
    await db.commit()
    return {"owner": owner, "acc": acc, "ds": ds, "a": plan_a, "b": plan_b, "real": real_now}


async def _cycle(factory, plan_id: uuid.UUID, now: datetime) -> None:
    async with factory() as session:
        async with session.begin():
            plan = await session.get(PaperPlan, plan_id)
            assert plan is not None
            await live_loop.run_cycle(session, plan, now=now)


async def _orders(factory) -> list[Order]:
    async with factory() as session:
        return list((await session.execute(select(Order).order_by(Order.created_at))).scalars())


async def _append_bar(factory, ds_id: uuid.UUID, ts: datetime, close: Decimal) -> None:
    async with factory() as session:
        async with session.begin():
            ds = await session.get(MarketDataset, ds_id)
            assert ds is not None
            session.add(
                MarketCandle(
                    dataset_id=ds.id,
                    ts=ts,
                    open=close,
                    high=close + Decimal("1"),
                    low=close - Decimal("1"),
                    close=close,
                    volume=Decimal("1000"),
                )
            )
            ds.last_ts = ts
            ds.row_count = (ds.row_count or 0) + 1


@pytest.mark.asyncio
async def test_other_plan_cannot_strategy_exit_a_fresh_position(test_engine) -> None:
    """The incident regression: plan A enters, plan B (same account) tries to
    strategy-exit 20 s later on the same bar -> blocked, no SELL exists."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    bar1 = live_loop.last_closed_bar_ts("1h", datetime.now(UTC))
    async with factory() as db:
        seeded = await _seed(db, bar1=bar1)
    plan_a, plan_b, real = seeded["a"], seeded["b"], seeded["real"]

    await _cycle(factory, plan_a.id, real)  # entry on bar1
    orders = await _orders(factory)
    buys = [o for o in orders if o.side == OrderSide.BUY.value]
    assert len(buys) == 1, f"expected the entry BUY, got {[(o.side, o.status) for o in orders]}"
    assert buys[0].status == "filled"
    assert buys[0].plan_id == plan_a.id  # attribution stamped at submit

    await _cycle(factory, plan_b.id, real + timedelta(seconds=20))  # same bar, other plan
    orders = await _orders(factory)
    sells = [o for o in orders if o.side == OrderSide.SELL.value]
    assert sells == [], f"non-owner strategy-exited the fresh position: {[(o.status) for o in sells]}"

    async with factory() as session:
        blocked = list(
            (
                await session.execute(
                    select(DecisionRecord).where(
                        DecisionRecord.kind == "exit",
                        DecisionRecord.outcome == "blocked",
                        DecisionRecord.reason == "not_owner",
                    )
                )
            ).scalars()
        )
    assert len(blocked) == 1
    assert blocked[0].payload.get("symbol") == "BTC/USDT"


@pytest.mark.asyncio
async def test_owner_strategy_exit_allowed_on_the_next_bar(test_engine) -> None:
    """Valid strategy exits still work: the owner plan exits on the NEXT
    bar's close (new data), one full bar after the entry."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    bar1 = live_loop.last_closed_bar_ts("1h", datetime.now(UTC))
    async with factory() as db:
        seeded = await _seed(db, bar1=bar1)
    plan_a, real = seeded["a"], seeded["real"]
    ds_id = seeded["ds"].id

    await _cycle(factory, plan_a.id, real)  # entry on bar1

    # The next evaluation bar must be computed exactly like run_cycle does
    # (now2 may cross one or two hour boundaries depending on the wall clock).
    now2 = real + timedelta(hours=1, minutes=5)
    bar2 = live_loop.last_closed_bar_ts("1h", now2)
    assert bar2 > bar1
    # Down-close after the jump => fast/slow cross-DOWN => strategy EXIT.
    await _append_bar(factory, ds_id, bar2, Decimal("98"))

    await _cycle(factory, plan_a.id, now2)
    orders = await _orders(factory)
    sells = [o for o in orders if o.side == OrderSide.SELL.value]
    assert len(sells) == 1, f"owner strategy exit missing: {[(o.side, o.status) for o in orders]}"
    assert sells[0].plan_id == plan_a.id
    assert sells[0].status == "filled"

    # Not a stop: close (98) stayed above the 3% hard stop (~97.1).
    async with factory() as session:
        stops = list(
            (
                await session.execute(
                    select(DecisionRecord).where(
                        DecisionRecord.kind == "stop_loss",
                        DecisionRecord.outcome == "triggered",
                    )
                )
            ).scalars()
        )
    assert stops == []


@pytest.mark.asyncio
async def test_hard_stop_still_closes_from_any_evaluator(test_engine) -> None:
    """Valid price conditions bypass the ownership guard: a 3% stop breach
    on the next bar must sell even when evaluated by the non-owner plan."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    bar1 = live_loop.last_closed_bar_ts("1h", datetime.now(UTC))
    async with factory() as db:
        seeded = await _seed(db, bar1=bar1)
    plan_a, plan_b, real = seeded["a"], seeded["b"], seeded["real"]
    ds_id = seeded["ds"].id

    await _cycle(factory, plan_a.id, real)  # entry on bar1

    now2 = real + timedelta(hours=1, minutes=5)
    bar2 = live_loop.last_closed_bar_ts("1h", now2)
    assert bar2 > bar1
    # 96 <= avg_entry(~100.11) * 0.97 (~97.1): hard stop breached.
    await _append_bar(factory, ds_id, bar2, Decimal("96"))

    await _cycle(factory, plan_b.id, now2)
    orders = await _orders(factory)
    sells = [o for o in orders if o.side == OrderSide.SELL.value]
    assert len(sells) == 1, f"stop-loss did not fire: {[(o.side, o.status) for o in orders]}"
    assert sells[0].status == "filled"

    async with factory() as session:
        stops = list(
            (
                await session.execute(
                    select(DecisionRecord).where(
                        DecisionRecord.kind == "stop_loss",
                        DecisionRecord.outcome == "triggered",
                    )
                )
            ).scalars()
        )
    assert len(stops) == 1


@pytest.mark.asyncio
async def test_legacy_entry_without_plan_id_caught_by_entry_bar_rule(test_engine) -> None:
    """Entries stamped before attribution existed (plan_id NULL) cannot be
    strategy-exited on their own entry bar either."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    bar1 = live_loop.last_closed_bar_ts("1h", datetime.now(UTC))
    async with factory() as db:
        seeded = await _seed(db, bar1=bar1)
    plan_a, plan_b, real = seeded["a"], seeded["b"], seeded["real"]

    await _cycle(factory, plan_a.id, real)  # entry on bar1

    # Simulate a legacy row: no attribution on the entry order.
    async with factory() as session:
        async with session.begin():
            buy = (
                await session.execute(select(Order).where(Order.side == OrderSide.BUY.value).limit(1))
            ).scalar_one()
            buy.plan_id = None

    await _cycle(factory, plan_b.id, real + timedelta(seconds=20))
    orders = await _orders(factory)
    assert [o for o in orders if o.side == OrderSide.SELL.value] == []

    async with factory() as session:
        blocked = list(
            (
                await session.execute(
                    select(DecisionRecord).where(
                        DecisionRecord.kind == "exit",
                        DecisionRecord.outcome == "blocked",
                        DecisionRecord.reason == "entry_bar",
                    )
                )
            ).scalars()
        )
    assert len(blocked) == 1
