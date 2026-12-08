from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.constants import Environment, PlanStatus
from app.models.live import PaperPlan, PaperPlanLeg
from app.models.portfolio import PortfolioPolicy
from scripts import update_plan_params
from scripts.update_plan_params import merge_params, parse_params, update_leg_params
from tests import factories


def _leg(horizon: str, symbol: str, params: dict) -> PaperPlanLeg:
    return PaperPlanLeg(
        plan_id=uuid4(),
        dataset_id=uuid4(),
        instrument_id=uuid4(),
        symbol=symbol,
        strategy_code="mean_reversion_zscore",
        strategy_version="1.0.0",
        params=params,
        horizon=horizon,
        spread_bps=Decimal("5"),
    )


def test_merge_params_overlays_patch() -> None:
    existing = {"period": 12, "enter_z": "-1.5", "exit_z": "-0.2"}
    result = merge_params(existing, {"enter_z": "-2.5"})
    assert result == {"period": 12, "enter_z": "-2.5", "exit_z": "-0.2"}
    # original untouched
    assert existing == {"period": 12, "enter_z": "-1.5", "exit_z": "-0.2"}


def test_merge_params_rejects_non_object_patch() -> None:
    with pytest.raises(ValueError, match="must be an object"):
        merge_params({"a": 1}, "-2.5")  # type: ignore[arg-type]


def test_update_leg_params_targets_only_matching_horizons() -> None:
    ultra = _leg("ultra_short", "BTC/USDT", {"enter_z": "-1.5", "period": 12})
    short = _leg("short", "BTC/USDT", {"enter_z": "-2", "period": 30})
    mid = _leg("mid", "BTC/USDT", {"fast": 20, "slow": 50})

    changes = update_leg_params(
        [ultra, short, mid],
        {"ultra_short": {"enter_z": "-2.5"}, "short": {"enter_z": "-3.0"}},
    )

    assert ultra.params == {"enter_z": "-2.5", "period": 12}
    assert short.params == {"enter_z": "-3.0", "period": 30}
    assert mid.params == {"fast": 20, "slow": 50}  # untouched
    assert len(changes) == 2
    assert all("->" in change for change in changes)

    # idempotent: a second run reports no changes
    assert update_leg_params([ultra, short, mid], {"ultra_short": {"enter_z": "-2.5"}}) == []


def test_update_leg_params_rejects_unknown_horizon() -> None:
    with pytest.raises(ValueError, match="unknown horizon"):
        update_leg_params(
            [_leg("mid", "BTC/USDT", {"fast": 20})],
            {"ultra_short": {"enter_z": "-2.5"}},
        )


def test_update_leg_params_rejects_empty_inputs() -> None:
    with pytest.raises(ValueError, match="no legs"):
        update_leg_params([], {"ultra_short": {"enter_z": "-2.5"}})
    with pytest.raises(ValueError, match="params_by_horizon is empty"):
        update_leg_params([_leg("ultra_short", "BTC/USDT", {})], {})
    with pytest.raises(ValueError, match="non-empty object"):
        update_leg_params([_leg("ultra_short", "BTC/USDT", {})], {"ultra_short": {}})


def test_parse_params_shapes_and_errors() -> None:
    assert parse_params('{"ultra_short": {"enter_z": "-2.5"}}') == {"ultra_short": {"enter_z": "-2.5"}}
    with pytest.raises(ValueError, match="not valid JSON"):
        parse_params("{oops")
    with pytest.raises(ValueError, match="non-empty JSON object"):
        parse_params("[]")
    with pytest.raises(ValueError, match="non-empty JSON object"):
        parse_params("{}")


async def test_run_end_to_end_persists_changes(session_factory, db) -> None:
    """_run() merges params against the real (test) database."""
    owner = await factories.user(db, f"params-{uuid4().hex[:6]}@example.test")
    acc = await factories.account(db, owner, environment=Environment.PAPER.value)
    inst = await factories.instrument(db, acc)
    ds = await factories.dataset_with_bars(db, owner, count=80)
    policy = PortfolioPolicy(user_id=owner.id, name="default-policy")
    db.add(policy)
    await db.flush()

    plan = PaperPlan(
        user_id=owner.id,
        account_id=acc.id,
        policy_id=policy.id,
        name="Params-Test",
        timeframe="1h",
        hypothesis="e2e params update",
        stop_loss_pct=Decimal("3"),
        risk_per_trade_pct=Decimal("1"),
        status=PlanStatus.RUNNING.value,
    )
    db.add(plan)
    await db.flush()
    db.add(
        PaperPlanLeg(
            plan_id=plan.id,
            dataset_id=ds.id,
            instrument_id=inst.id,
            symbol="BTC/USDT",
            strategy_code="mean_reversion_zscore",
            strategy_version="1.0.0",
            params={"enter_z": "-1.5", "period": 12},
            horizon="ultra_short",
            spread_bps=Decimal("5"),
        )
    )
    db.add(
        PaperPlanLeg(
            plan_id=plan.id,
            dataset_id=ds.id,
            instrument_id=inst.id,
            symbol="BTC/USDT",
            strategy_code="trend_sma_cross",
            strategy_version="1.0.0",
            params={"fast": 20, "slow": 50},
            horizon="mid",
            spread_bps=Decimal("5"),
        )
    )
    await db.commit()

    report = await update_plan_params._run('{"ultra_short": {"enter_z": "-2.5"}}')
    assert "1 leg(s) updated" in report

    async with session_factory() as check:
        legs = list((await check.execute(select(PaperPlanLeg))).scalars())
    ultra = next(leg for leg in legs if leg.horizon == "ultra_short")
    mid = next(leg for leg in legs if leg.horizon == "mid")
    assert ultra.params == {"enter_z": "-2.5", "period": 12}
    assert mid.params == {"fast": 20, "slow": 50}
