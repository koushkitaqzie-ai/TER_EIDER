"""Trailing-stop / take-profit risk-layer math (shared live + backtest).

The stop level, trailing arming, and take-profit checks live in
`app.services.positions` so the live loop and the backtest engine cannot
drift apart (freqtrade-style trailing stop concept, close-based fills).
"""

from decimal import Decimal

from app.services import positions

D = Decimal


def test_stop_level_is_entry_based_by_default() -> None:
    level = positions.stop_level(D("100"), D("3"))
    assert level == D("97")
    # trailing requested but no peak yet -> base level
    assert positions.stop_level(D("100"), D("3"), peak=None, trailing_active=True) == D("97")
    # peak at/below entry never lowers the stop
    assert positions.stop_level(D("100"), D("3"), peak=D("95"), trailing_active=True) == D("97")


def test_stop_level_ratchets_to_peak_when_trailing() -> None:
    level = positions.stop_level(D("100"), D("3"), peak=D("130"), trailing_active=True)
    assert level == D("130") * D("0.97")
    # peak barely above entry ratchets the level up (101 * 0.97 = 97.97),
    # and the ratchet can never push the level below the base (97)
    level = positions.stop_level(D("100"), D("3"), peak=D("101"), trailing_active=True)
    assert level == D("97.97")
    assert level > positions.stop_level(D("100"), D("3"))
    # peak == entry -> identical to the base level
    assert positions.stop_level(D("100"), D("3"), peak=D("100"), trailing_active=True) == D("97")
    # inactive trailing -> unchanged base (live default)
    assert positions.stop_level(D("100"), D("3"), peak=D("130"), trailing_active=False) == D("97")


def test_stop_hit_backwards_compatible_and_trailing_aware() -> None:
    # 3-arg form keeps the original contract
    assert positions.stop_hit(D("97"), D("100"), D("3")) is True
    assert positions.stop_hit(D("97.01"), D("100"), D("3")) is False
    # trailing armed: 126 is a stop hit when peak=130, but not against base
    assert positions.stop_hit(D("126"), D("100"), D("3"), peak=D("130"), trailing_active=True)
    assert positions.stop_hit(D("126"), D("100"), D("3"), peak=D("130"), trailing_active=False) is False
    # zero stop disables
    assert positions.stop_level(D("100"), D("0")) is None


def test_take_profit_hit_boundaries() -> None:
    assert positions.take_profit_hit(D("110"), D("100"), D("10")) is True
    assert positions.take_profit_hit(D("109.99"), D("100"), D("10")) is False
    # zero/absent disables
    assert positions.take_profit_hit(D("999"), D("100"), D("0")) is False
    assert positions.take_profit_hit(D("999"), D("100"), D("-1")) is False


def test_param_pct_parsing() -> None:
    assert positions.param_pct({"a": "2.5"}, "a") == D("2.5")
    assert positions.param_pct({"a": 4}, "a") == D("4")
    # absent / garbage / non-positive all mean OFF
    assert positions.param_pct({}, "a") == D("0")
    assert positions.param_pct({"a": "soon"}, "a") == D("0")
    assert positions.param_pct({"a": -2}, "a") == D("0")
    assert positions.param_pct({"a": True}, "a") == D("0")


def test_param_bool_parsing() -> None:
    assert positions.param_bool({"t": True}, "t") is True
    assert positions.param_bool({"t": "true"}, "t") is True
    assert positions.param_bool({"t": "YES"}, "t") is True
    assert positions.param_bool({"t": "1"}, "t") is True
    assert positions.param_bool({"t": 1}, "t") is True
    assert positions.param_bool({"t": False}, "t") is False
    assert positions.param_bool({"t": "0"}, "t") is False
    assert positions.param_bool({}, "t") is False
    assert positions.param_bool({"t": None}, "t") is False
