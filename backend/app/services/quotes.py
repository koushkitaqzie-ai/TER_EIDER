from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.constants import MAX_QUOTE_AGE_SECONDS, MAX_QUOTE_FUTURE_SECONDS
from app.core.errors import StaleQuote
from app.models.feed import LiveQuote


async def store(
    session,
    exchange_code: str,
    symbol_internal: str,
    bid: Decimal,
    ask: Decimal,
    as_of: datetime,
) -> None:
    if bid <= 0 or ask <= bid:
        raise ValueError("quote must have 0 < bid < ask")
    mid = (bid + ask) / Decimal("2")
    await session.execute(
        pg_insert(LiveQuote)
        .values(
            exchange_code=exchange_code,
            symbol_internal=symbol_internal,
            bid=bid,
            ask=ask,
            mid=mid,
            as_of=as_of,
        )
        .on_conflict_do_update(
            index_elements=[LiveQuote.exchange_code, LiveQuote.symbol_internal],
            set_={"bid": bid, "ask": ask, "mid": mid, "as_of": as_of},
        )
    )


async def fresh_quote(session, exchange_code: str, symbol: str) -> LiveQuote:
    quote = await session.get(LiveQuote, (exchange_code, symbol))
    if quote is None:
        raise StaleQuote(symbol, 2**31 - 1, MAX_QUOTE_AGE_SECONDS)
    age = int((datetime.now(UTC) - quote.as_of).total_seconds())
    if age > MAX_QUOTE_AGE_SECONDS or age < -MAX_QUOTE_FUTURE_SECONDS:
        raise StaleQuote(symbol, age, MAX_QUOTE_AGE_SECONDS)
    return quote
