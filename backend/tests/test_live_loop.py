import uuid
from datetime import UTC, datetime

from app.services.live_loop import (
    client_order_id,
    last_closed_bar_ts,
)
from app.services.strategies import Signal


def test_client_order_id_is_deterministic() -> None:
    plan_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    bar_ts = datetime(2026, 1, 1, tzinfo=UTC)
    first = client_order_id(
        plan_id,
        "BTC/USDT",
        bar_ts,
        Signal.ENTER_LONG,
    )
    second = client_order_id(
        plan_id,
        "BTC/USDT",
        bar_ts,
        Signal.ENTER_LONG,
    )
    assert first == second
    assert len(first) <= 64


def test_last_closed_bar_excludes_forming_bar() -> None:
    now = datetime(
        2026,
        1,
        1,
        12,
        34,
        20,
        tzinfo=UTC,
    )
    assert last_closed_bar_ts(
        "1m",
        now,
    ) == datetime(
        2026,
        1,
        1,
        12,
        33,
        tzinfo=UTC,
    )
