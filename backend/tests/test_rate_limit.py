import pytest

from app.services.exchange.rate_limit import (
    CircuitBreaker,
    RateLimiter,
)


@pytest.mark.asyncio
async def test_rate_limiter_accepts_valid_weight() -> None:
    limiter = RateLimiter(2, 1)
    await limiter.acquire(1)
    await limiter.acquire(1)


def test_circuit_breaker_opens() -> None:
    breaker = CircuitBreaker(
        failure_threshold=2,
        cooldown_seconds=60,
    )
    breaker.record_failure()
    assert not breaker.is_open
    breaker.record_failure()
    assert breaker.is_open
    breaker.record_success()
    assert not breaker.is_open
