"""refresh_calibrations: the scorer's NO_CALIBRATION gate needs rows.

Nothing else in the repository writes StrategyCalibration, so this script
is the sole producer. It must create a row for a running plan's leg with
the leg's LIVE params and be idempotent on re-run (same bars + same params
-> same checksum -> update instead of duplicate).
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.live import PaperPlan, PaperPlanLeg
from app.models.portfolio import PortfolioPolicy, StrategyCalibration
from scripts.refresh_calibrations import _calibrate
from tests import factories

LIVE_PARAMS = {
    "period": "20",
    "enter_z": "-1.75",
    "exit_z": "-0.3",
    "regime_gate": True,
}


async def _seed_running_plan(session) -> tuple[PaperPlan, PaperPlanLeg]:
    owner = await factories.user(session)
    account = await factories.account(session, owner)
    instrument = await factories.instrument(session, account)
    policy = PortfolioPolicy(user_id=owner.id, name=f"cal-{uuid.uuid4().hex[:6]}")
    session.add(policy)
    await session.flush()
    dataset = await factories.dataset_with_bars(session, owner, count=300)
    plan = PaperPlan(
        user_id=owner.id,
        account_id=account.id,
        policy_id=policy.id,
        name=f"cal-{uuid.uuid4().hex[:6]}",
        timeframe="1h",
        hypothesis="calibration test",
        stop_loss_pct=Decimal("3"),
        risk_per_trade_pct=Decimal("1"),
        status="running",
    )
    session.add(plan)
    await session.flush()
    leg = PaperPlanLeg(
        plan_id=plan.id,
        dataset_id=dataset.id,
        instrument_id=instrument.id,
        symbol="BTC/USDT",
        strategy_code="mean_reversion_zscore",
        strategy_version="1.0.0",
        params=dict(LIVE_PARAMS),
        horizon="ultra",
        spread_bps=Decimal("0.5"),
    )
    session.add(leg)
    await session.commit()
    return plan, leg


async def test_creates_then_updates_calibration_row(test_engine) -> None:
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        plan, leg = await _seed_running_plan(session)

    rc = await _calibrate(None)
    assert rc == 0

    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        rows = list(
            (
                await session.execute(
                    select(StrategyCalibration).where(StrategyCalibration.dataset_id == leg.dataset_id)
                )
            ).scalars()
        )
        assert len(rows) == 1
        row = rows[0]
        assert row.user_id == plan.user_id
        assert row.symbol == "BTC/USDT"
        assert row.strategy_code == "mean_reversion_zscore"
        assert dict(row.params) == LIVE_PARAMS
        assert row.trade_count >= 0
        assert row.calibrated_through is not None
        assert row.is_stale is False

    # Re-run with identical bars + params: same checksum -> update, not a
    # duplicate row (the table's unique key includes the checksum).
    rc = await _calibrate(None)
    assert rc == 0

    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    async with factory() as session:
        count = (
            await session.execute(
                select(func.count(StrategyCalibration.id)).where(
                    StrategyCalibration.dataset_id == leg.dataset_id
                )
            )
        ).scalar_one()
        assert count == 1
