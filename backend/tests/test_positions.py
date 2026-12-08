from decimal import Decimal

from app.services.positions import average_entries, stop_hit

D = Decimal


def test_average_entries_open_long() -> None:
    rows = [
        ("BTC/USDT", "buy", D("1"), D("100"), D("1")),
        ("BTC/USDT", "buy", D("1"), D("110"), D("1")),
    ]
    # cost basis includes fees: (100+1 + 110+1) / 2 = 106
    assert average_entries(rows) == {"BTC/USDT": D("106")}


def test_average_entries_sell_reduces_at_running_average() -> None:
    rows = [
        ("BTC/USDT", "buy", D("2"), D("100"), D("0")),
        ("BTC/USDT", "sell", D("1"), D("90"), D("0")),
    ]
    # remaining 1 unit keeps the 100 average
    assert average_entries(rows) == {"BTC/USDT": D("100")}


def test_average_entries_flat_symbol_dropped() -> None:
    rows = [
        ("BTC/USDT", "buy", D("1"), D("100"), D("0")),
        ("BTC/USDT", "sell", D("1"), D("90"), D("0")),
    ]
    assert average_entries(rows) == {}


def test_average_entries_ignores_sell_without_position() -> None:
    rows = [("BTC/USDT", "sell", D("1"), D("90"), D("0"))]
    assert average_entries(rows) == {}


def test_stop_hit_boundaries() -> None:
    entry = D("100")
    # 3% stop -> level 97
    assert stop_hit(D("97"), entry, D("3")) is True  # exactly at the level
    assert stop_hit(D("96.99"), entry, D("3")) is True
    assert stop_hit(D("97.01"), entry, D("3")) is False
    assert stop_hit(D("90"), entry, D("3")) is True


def test_stop_hit_disabled_by_zero_pct_or_flat_entry() -> None:
    assert stop_hit(D("1"), D("100"), D("0")) is False
    assert stop_hit(D("1"), D("0"), D("3")) is False
