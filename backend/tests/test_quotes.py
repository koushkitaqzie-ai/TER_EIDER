from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.errors import StaleQuote
from app.models.feed import LiveQuote
from app.services.quotes import fresh_quote


@pytest.mark.asyncio
async def test_stale_quote_is_rejected(db) -> None:
    db.add(
        LiveQuote(
            exchange_code="binance",
            symbol_internal="BTC/USDT",
            bid=Decimal("99"),
            ask=Decimal("101"),
            mid=Decimal("100"),
            as_of=datetime.now(UTC) - timedelta(minutes=5),
        )
    )
    await db.commit()
    with pytest.raises(StaleQuote):
        await fresh_quote(
            db,
            "binance",
            "BTC/USDT",
        )
