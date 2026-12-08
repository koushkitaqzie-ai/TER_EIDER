import logging

from app.core.errors import DomainError
from app.services.exchange.base import ExchangeAdapter
from app.services.exchange.binance import BinanceAdapter
from app.services.exchange.coinbase import CoinbaseAdapter
from app.services.exchange.http import PublicHttpClient
from app.services.exchange.kraken import KrakenAdapter
from app.services.exchange.rate_limit import CircuitBreaker, RateLimiter

log = logging.getLogger("cts.exchange.registry")

ADAPTERS: dict[str, type[ExchangeAdapter]] = {
    "binance": BinanceAdapter,
    "kraken": KrakenAdapter,
    "coinbase": CoinbaseAdapter,
}
UNIMPLEMENTED = {
    "bybit": "Bybit adapter is not implemented",
    "okx": "OKX adapter is not implemented",
}
BUDGETS = {
    "binance": (600, 60),
    "kraken": (60, 60),
    "coinbase": (150, 60),
}
QUOTE_INTERVAL_SECONDS = {"binance": 10, "kraken": 10, "coinbase": 10}

_instances: dict[str, tuple[ExchangeAdapter, PublicHttpClient]] = {}
_breakers: dict[str, CircuitBreaker] = {}


def build(code: str) -> tuple[ExchangeAdapter, PublicHttpClient]:
    try:
        adapter_type = ADAPTERS[code]
    except KeyError as exc:
        raise ValueError(UNIMPLEMENTED.get(code, f"unknown exchange {code}")) from exc
    capacity, window = BUDGETS[code]
    client = PublicHttpClient(code, RateLimiter(capacity, window))
    return adapter_type(client), client


def get(code: str) -> ExchangeAdapter:
    if code not in _instances:
        _instances[code] = build(code)
    return _instances[code][0]


def breaker(code: str) -> CircuitBreaker:
    return _breakers.setdefault(code, CircuitBreaker())


async def warm_up() -> None:
    for code in ADAPTERS:
        try:
            await get(code).fetch_instruments()
            breaker(code).record_success()
        except DomainError as exc:
            log.warning("warm-up failed for %s: %s", code, exc.message)
            breaker(code).record_failure()


async def close_all() -> None:
    for _, client in _instances.values():
        await client.aclose()
    _instances.clear()
