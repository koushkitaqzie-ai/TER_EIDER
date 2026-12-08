"""The single outbound allow-list. Every HTTP request the system can make is
checked here first; there is no bypass. Rule 11: public market data only, GET
only, no credential may ever appear in a request.

Adding a host or a path here is a security change and is reviewed as one."""

import posixpath
from dataclasses import dataclass
from typing import Final
from urllib.parse import parse_qs, urlsplit

from app.core.errors import EgressPolicyViolation

MAX_RESPONSE_BYTES: Final[int] = 8 * 1024 * 1024
CONNECT_TIMEOUT_SECONDS: Final[float] = 5.0
READ_TIMEOUT_SECONDS: Final[float] = 15.0
USER_AGENT: Final[str] = "cts/4.2 (+public-market-data-only)"


@dataclass(frozen=True)
class HostPolicy:
    scheme: str
    path_prefixes: tuple[str, ...]


ALLOWED_HOSTS: Final[dict[str, HostPolicy]] = {
    "api.binance.com": HostPolicy(
        "https", ("/api/v3/exchangeInfo", "/api/v3/klines", "/api/v3/ticker/bookTicker", "/api/v3/time")
    ),
    "api.kraken.com": HostPolicy(
        "https", ("/0/public/AssetPairs", "/0/public/OHLC", "/0/public/Ticker", "/0/public/Time")
    ),
    "api.exchange.coinbase.com": HostPolicy("https", ("/products", "/time")),
}

# Nothing that could carry a credential may appear in a request, in any form.
FORBIDDEN_HEADERS: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "x-mbx-apikey",
        "api-key",
        "x-api-key",
        "api-sign",
        "cb-access-key",
        "cb-access-sign",
        "cb-access-passphrase",
        "cb-access-timestamp",
        "cookie",
        "x-auth-token",
    }
)
FORBIDDEN_QUERY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "apikey",
        "api_key",
        "key",
        "secret",
        "signature",
        "sign",
        "token",
        "passphrase",
        "nonce",
    }
)


def allowed_hostnames() -> list[str]:
    """Used by infra/resolve_allowlist.sh so the firewall and the code can never
    drift apart."""
    return sorted(ALLOWED_HOSTS)


def _normalised_path(path: str) -> str:
    if not path.startswith("/"):
        raise EgressPolicyViolation("path must be absolute")
    for bad in ("//", "/.", "\\", "%"):
        if bad in path:
            raise EgressPolicyViolation(f"path contains a disallowed sequence {bad!r}: {path}")
    normalised = posixpath.normpath(path)
    if normalised != path:
        raise EgressPolicyViolation(f"path does not normalise to itself: {path}")
    return normalised


def _prefix_allows(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def assert_public_request(method: str, url: str, headers: dict[str, str]) -> None:
    if method.upper() != "GET":
        raise EgressPolicyViolation(f"only GET is allowed, got {method}")

    parts = urlsplit(url)
    if parts.username or parts.password:
        raise EgressPolicyViolation("userinfo in a URL is never permitted")
    policy = ALLOWED_HOSTS.get((parts.hostname or "").lower())
    if policy is None:
        raise EgressPolicyViolation(f"host is not allow-listed: {parts.hostname}")
    if parts.scheme != policy.scheme:
        raise EgressPolicyViolation(f"scheme must be {policy.scheme}, got {parts.scheme}")
    if parts.port not in (None, 443):
        raise EgressPolicyViolation(f"port is not allowed: {parts.port}")
    if parts.fragment:
        raise EgressPolicyViolation("fragments are not permitted")

    path = _normalised_path(parts.path)
    if not any(_prefix_allows(path, p) for p in policy.path_prefixes):
        raise EgressPolicyViolation(f"path is not allow-listed: {path}")

    banned = {k.lower() for k in headers} & FORBIDDEN_HEADERS
    if banned:
        raise EgressPolicyViolation(f"credential headers are never permitted: {sorted(banned)}")
    banned_q = {k.lower() for k in parse_qs(parts.query, keep_blank_values=True)} & FORBIDDEN_QUERY_KEYS
    if banned_q:
        raise EgressPolicyViolation(f"credential-like query parameters: {sorted(banned_q)}")
