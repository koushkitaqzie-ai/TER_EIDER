from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.core.errors import ExchangeResponseInvalid
from app.services.exchange.base import (
    RawCandle,
    dedupe_in_batch,
    drop_unclosed,
)


def candle(ts: datetime, close: str = "100") -> RawCandle:
    price = Decimal(close)
    return RawCandle(
        ts=ts,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=Decimal("1"),
    )


def test_drop_unclosed_candle() -> None:
    now = datetime(2026, 1, 1, 12, 0, 2, tzinfo=UTC)
    rows = [
        candle(datetime(2026, 1, 1, 11, 58, tzinfo=UTC)),
        candle(datetime(2026, 1, 1, 11, 59, tzinfo=UTC)),
    ]
    result = drop_unclosed(rows, "1m", now)
    assert [row.ts.minute for row in result] == [58]


def test_conflicting_duplicate_is_refused() -> None:
    ts = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ExchangeResponseInvalid):
        dedupe_in_batch(
            [candle(ts, "100"), candle(ts, "101")],
            "test",
        )
