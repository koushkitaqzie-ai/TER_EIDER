from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.core.constants import CLOSE_GRACE_SECONDS, TIMEFRAME_SECONDS
from app.core.decimals import parse
from app.core.errors import ExchangeResponseInvalid


@dataclass(frozen=True)
class AdapterCapabilities:
    timeframes: frozenset[str]
    max_candles_per_request: int
    supports_historical_range: bool


@dataclass(frozen=True)
class InstrumentInfo:
    symbol_internal: str
    symbol_external: str
    base_asset: str
    quote_asset: str
    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    is_tradable: bool


@dataclass(frozen=True)
class RawCandle:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class QuoteTick:
    symbol_external: str
    bid: Decimal
    ask: Decimal
    as_of: datetime


class ExchangeAdapter(ABC):
    code: str
    capabilities: AdapterCapabilities

    def __init__(self, client) -> None:
        self.client = client

    @abstractmethod
    async def fetch_instruments(self) -> list[InstrumentInfo]: ...

    @abstractmethod
    async def fetch_candles(
        self,
        symbol_external: str,
        timeframe: str,
        start: datetime | None,
        end: datetime | None,
    ) -> list[RawCandle]: ...

    @abstractmethod
    async def fetch_quotes(self, symbols_external: list[str]) -> list[QuoteTick]: ...


def is_closed(ts: datetime, timeframe: str, now: datetime) -> bool:
    step = TIMEFRAME_SECONDS[timeframe]
    return int(ts.timestamp()) + step + CLOSE_GRACE_SECONDS <= int(now.timestamp())


def drop_unclosed(candles: list[RawCandle], timeframe: str, now: datetime) -> list[RawCandle]:
    return [row for row in candles if is_closed(row.ts, timeframe, now)]


def dedupe_in_batch(candles: list[RawCandle], exchange: str) -> list[RawCandle]:
    seen: dict[datetime, RawCandle] = {}
    for candle in candles:
        prior = seen.get(candle.ts)
        if prior is None:
            seen[candle.ts] = candle
        elif prior != candle:
            raise ExchangeResponseInvalid(
                exchange, f"different candles share timestamp {candle.ts.isoformat()}"
            )
    return sorted(seen.values(), key=lambda row: row.ts)


def decimal_value(raw: object, field: str, exchange: str) -> Decimal:
    try:
        return parse(raw, field)
    except ValueError as exc:
        raise ExchangeResponseInvalid(exchange, str(exc)) from exc


def optional_decimal(raw: object, field: str, exchange: str, default: str = "0") -> Decimal:
    return Decimal(default) if raw in (None, "") else decimal_value(raw, field, exchange)
