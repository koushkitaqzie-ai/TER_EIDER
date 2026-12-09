"""The engine must wait for the feed instead of racing it.

Before this wait, 746 of 747 live cycles in a 48h window observed
`bar_not_ingested` (the cycle starts ~20s after the hour; the feed's tail
needs ~60-90s) and the robot never placed a single order.
"""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.live import PaperPlan, PaperPlanLeg, PlanCycle
from app.models.portfolio import PortfolioPolicy
from app.services.live_loop import last_closed_bar_ts
from app.workers.engine_worker import _wait_for_fresh_bars
from tests import factories

NOW = datetime(2026, 1, 2, 12, 30, tzinfo=UTC)


async def _seed_plan(session):
    owner = await factories.user(session)
    account = await factories.account(session, owner)
    instrument = await factories.instrument(session, account)
    policy = PortfolioPolicy(user_id=owner.id, name=f"wait-{uuid.uuid4().hex[:6]}")
    session.add(policy)
    await session.flush()
    # Bars run 2026-01-01 .. +299h, so NOW's bar (01-02 12:00) is covered.
    dataset = await factories.dataset_with_bars(session, owner, count=300)
    plan = PaperPlan(
        user_id=owner.id,
        account_id=account.id,
        policy_id=policy.id,
        name=f"wait-{uuid.uuid4().hex[:6]}",
        timeframe="1h",
        hypothesis="wait test",
        stop_loss_pct=Decimal("3"),
        risk_per_trade_pct=Decimal("1"),
        status="running",
    )
    session.add(plan)
    await session.flush()
    session.add(
        PaperPlanLeg(
            plan_id=plan.id,
            dataset_id=dataset.id,
            instrument_id=instrument.id,
            symbol="BTC/USDT",
            strategy_code="trend_sma_cross",
            strategy_version="1.0.0",
            params={},
            horizon="mid",
            spread_bps=Decimal("0.5"),
        )
    )
    await session.commit()
    return plan, dataset


async def test_returns_immediately_when_bar_is_ingested(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        plan, _dataset = await _seed_plan(session)
    started = time.monotonic()
    await _wait_for_fresh_bars(plan.id, NOW)
    # Fresh data must not consume any of the wait budget.
    assert time.monotonic() - started < 5.0


async def test_waits_until_timeout_when_bar_is_missing(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        plan, dataset = await _seed_plan(session)
        dataset.last_ts = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        await session.commit()
    started = time.monotonic()
    await _wait_for_fresh_bars(plan.id, NOW, max_wait_seconds=0.3, poll=0.05)
    elapsed = time.monotonic() - started
    # It polled instead of crashing, and gave up only at the deadline.
    assert 0.25 <= elapsed < 5.0


async def test_completed_cycle_skips_the_wait(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        plan, dataset = await _seed_plan(session)
        dataset.last_ts = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
        session.add(
            PlanCycle(
                plan_id=plan.id,
                bar_ts=last_closed_bar_ts("1h", NOW),
                status="completed",
                summary={},
                started_at=NOW,
            )
        )
        await session.commit()
    started = time.monotonic()
    await _wait_for_fresh_bars(plan.id, NOW, max_wait_seconds=30.0, poll=0.05)
    # The hour was already served: no timeout, no extra polling.
    assert time.monotonic() - started < 1.0
