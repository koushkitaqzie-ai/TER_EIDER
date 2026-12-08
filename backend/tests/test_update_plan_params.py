from decimal import Decimal
from uuid import uuid4

import pytest

from app.models.live import PaperPlanLeg
from scripts.update_plan_params import merge_params, parse_params, update_leg_params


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
