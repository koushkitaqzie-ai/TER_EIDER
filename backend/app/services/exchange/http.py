import asyncio
import json
import random
from dataclasses import dataclass

import httpx

from app.core import net_policy
from app.core.errors import ExchangeUnavailable
from app.services.exchange.rate_limit import RateLimiter


@dataclass(frozen=True)
class HttpResponse:
    status: int
    payload: object
    headers: dict[str, str]
    elapsed_ms: int


class PublicHttpClient:
    def __init__(self, exchange_code: str, limiter: RateLimiter) -> None:
        self.exchange_code = exchange_code
        self.limiter = limiter
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=net_policy.CONNECT_TIMEOUT_SECONDS,
                read=net_policy.READ_TIMEOUT_SECONDS,
                write=5,
                pool=5,
            ),
            follow_redirects=False,
            headers={"User-Agent": net_policy.USER_AGENT, "Accept": "application/json"},
        )

    async def get(self, url: str, *, weight: int = 1) -> HttpResponse:
        headers = {"User-Agent": net_policy.USER_AGENT, "Accept": "application/json"}
        net_policy.assert_public_request("GET", url, headers)
        last_error = "unknown"
        for attempt in range(1, 5):
            await self.limiter.acquire(weight)
            try:
                started = asyncio.get_running_loop().time()
                async with self._client.stream("GET", url, headers=headers) as response:
                    if response.is_redirect:
                        raise ExchangeUnavailable(self.exchange_code, "redirects are forbidden")
                    if response.status_code in (418, 429, 503):
                        self.limiter.penalise()
                        last_error = f"status {response.status_code}"
                        await self._sleep(attempt, response.headers.get("Retry-After"))
                        continue
                    if response.status_code >= 500:
                        last_error = f"status {response.status_code}"
                        await self._sleep(attempt, None)
                        continue
                    if response.status_code != 200:
                        raise ExchangeUnavailable(self.exchange_code, f"status {response.status_code}")

                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > net_policy.MAX_RESPONSE_BYTES:
                            raise ExchangeUnavailable(self.exchange_code, "response exceeds byte cap")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    elapsed_ms = int((asyncio.get_running_loop().time() - started) * 1000)
                    response_headers = {key.lower(): value for key, value in response.headers.items()}
            except httpx.HTTPError as exc:
                last_error = f"transport error: {type(exc).__name__}"
                await self._sleep(attempt, None)
                continue

            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                raise ExchangeUnavailable(self.exchange_code, "response is not JSON") from exc
            self.limiter.observe_headers(response_headers)
            return HttpResponse(200, payload, response_headers, elapsed_ms)
        raise ExchangeUnavailable(self.exchange_code, f"gave up after four attempts: {last_error}")

    @staticmethod
    async def _sleep(attempt: int, retry_after: str | None) -> None:
        if retry_after is not None:
            try:
                await asyncio.sleep(min(max(float(retry_after), 0), 60))
                return
            except ValueError:
                pass
        await asyncio.sleep(random.uniform(0, min(2**attempt, 30)))

    async def aclose(self) -> None:
        await self._client.aclose()
