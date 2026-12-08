import asyncio
import time


class RateLimiter:
    def __init__(self, capacity: int, window_seconds: float) -> None:
        if capacity <= 0 or window_seconds <= 0:
            raise ValueError("capacity and window must be positive")
        self.capacity = float(capacity)
        self.window_seconds = float(window_seconds)
        self._tokens = float(capacity)
        self._updated = time.monotonic()
        self._penalty_until = 0.0
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        elapsed = now - self._updated
        self._tokens = min(
            self.capacity,
            self._tokens + elapsed * self.capacity / self.window_seconds,
        )
        self._updated = now

    async def acquire(self, weight: int = 1) -> None:
        if weight <= 0 or weight > self.capacity:
            raise ValueError("request weight is outside bucket capacity")
        while True:
            async with self._lock:
                self._refill()
                now = time.monotonic()
                penalty = max(self._penalty_until - now, 0.0)
                if penalty == 0 and self._tokens >= weight:
                    self._tokens -= weight
                    return
                token_wait = max((weight - self._tokens) * self.window_seconds / self.capacity, 0.0)
                wait = max(penalty, token_wait, 0.01)
            await asyncio.sleep(wait)

    def penalise(self, seconds: float = 10.0) -> None:
        self._penalty_until = max(self._penalty_until, time.monotonic() + seconds)

    def observe_headers(self, headers: dict[str, str]) -> None:
        raw = headers.get("x-mbx-used-weight-1m")
        if raw and raw.isdigit():
            self._tokens = min(self._tokens, max(self.capacity - int(raw), 0.0))


class CircuitBreaker:
    def __init__(self, failure_threshold: int = 5, cooldown_seconds: int = 60) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.failures = 0
        self.opened_at: float | None = None

    @property
    def is_open(self) -> bool:
        if self.opened_at is None:
            return False
        if time.monotonic() - self.opened_at >= self.cooldown_seconds:
            self.opened_at = None
            self.failures = 0
            return False
        return True

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.opened_at = time.monotonic()

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None
