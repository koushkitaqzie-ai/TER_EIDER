"""Unit tests for the native loss-streak entry guard (StoplossGuard concept)."""

from decimal import Decimal

from app.services.protections import (
    DEFAULT_STOPLOSS_GUARD,
    StoplossGuardPolicy,
    stoploss_guard_blocks,
)

D = Decimal


def test_default_policy_shape() -> None:
    assert DEFAULT_STOPLOSS_GUARD.lookback_bars == 168  # 7 days of 1h bars
    assert DEFAULT_STOPLOSS_GUARD.stop_limit == 3
    assert DEFAULT_STOPLOSS_GUARD.required_profit_pct == D("0")


def test_empty_and_disabled_never_block() -> None:
    assert not stoploss_guard_blocks([])
    assert not stoploss_guard_blocks([(0, D("-9"))] * 10, StoplossGuardPolicy(stop_limit=0))


def test_blocks_when_limit_reached_inside_window() -> None:
    events = [(0, D("-5")), (10, D("-2")), (20, D("-1"))]
    assert stoploss_guard_blocks(events)


def test_below_limit_does_not_block() -> None:
    assert not stoploss_guard_blocks([(0, D("-5")), (10, D("-2"))])


def test_stops_outside_lookback_do_not_count() -> None:
    too_old = [(200, D("-5")), (201, D("-4")), (202, D("-3"))]
    assert not stoploss_guard_blocks(too_old)
    # two too old + one fresh -> only one qualifying stop
    assert not stoploss_guard_blocks([(200, D("-5")), (201, D("-4")), (5, D("-3"))])


def test_age_boundary_is_inclusive() -> None:
    policy = StoplossGuardPolicy(lookback_bars=10, stop_limit=2)
    assert not stoploss_guard_blocks([(10, D("-1")), (11, D("-1"))], policy)
    assert stoploss_guard_blocks([(10, D("-1")), (9, D("-1"))], policy)


def test_profit_threshold_filters_winning_stops() -> None:
    # required_profit 0: only strictly losing stops count
    assert not stoploss_guard_blocks([(0, D("1")), (1, D("0")), (2, D("0.5"))])
    assert not stoploss_guard_blocks([(0, D("-1")), (1, D("-2")), (2, D("0"))])
    # custom threshold: sub-2% "wins" count as qualifying
    policy = StoplossGuardPolicy(required_profit_pct=D("2"))
    assert stoploss_guard_blocks([(0, D("1")), (1, D("1.5")), (2, D("1.9"))], policy)
