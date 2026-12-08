"""Configuration, secret redaction, and network guardrails for `alert_worker`."""

import logging
import os
import re
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

TELEGRAM_API_HOST: Final[str] = "api.telegram.org"

FORBIDDEN_ENV_PREFIXES: Final[tuple[str, ...]] = (
    "VAULT_",
    "AWS_SECRET",
    "AWS_ACCESS",
    "CTS_EXCHANGE_KEY",
    "CTS_API_KEY",
    "BINANCE_API",
    "KRAKEN_API",
    "COINBASE_API",
)

_TOKEN_RE = re.compile(r"(?:(?<=bot)|(?<![A-Za-z0-9]))\d{6,14}:[A-Za-z0-9_-]{20,}")


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Scrub Telegram bot tokens and explicit secrets before logging or display."""
    cleaned = _TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", text)
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


class RedactingFilter(logging.Filter):
    """Logging filter that strips bot tokens and sensitive identifiers."""

    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self._secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg, self._secrets)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_secrets(v, self._secrets) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(v, self._secrets) if isinstance(v, str) else v for v in record.args
                )
        return True


def parse_admin_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        if not item.isdigit():
            raise ValueError(f"TELEGRAM_ADMIN_IDS entry is not a positive integer: {item!r}")
        value = int(item)
        if value <= 0:
            raise ValueError("TELEGRAM_ADMIN_IDS must contain positive numeric IDs")
        ids.add(value)
    if not ids:
        raise ValueError("TELEGRAM_ADMIN_IDS must specify at least one numeric owner ID")
    return frozenset(ids)


@dataclass(frozen=True)
class BotConfig:
    bot_token: str
    admin_ids: frozenset[int]
    poll_timeout_seconds: int = 10
    monitor_interval_seconds: int = 5
    live_window_min_refresh_seconds: int = 15

    @classmethod
    def from_env(cls) -> "BotConfig":
        offenders = sorted(name for name in os.environ if name.upper().startswith(FORBIDDEN_ENV_PREFIXES))
        if offenders:
            raise SystemExit(
                f"alert_worker must never receive exchange or secret-store credentials: {offenders}"
            )

        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token or token.startswith("000000") or "placeholder" in token.lower():
            raise ValueError("TELEGRAM_BOT_TOKEN is missing or still a placeholder")
        if ":" not in token or len(token) < 25:
            raise ValueError("TELEGRAM_BOT_TOKEN has an invalid format")

        raw_admins = os.environ.get("TELEGRAM_ADMIN_IDS", "").strip()
        admin_ids = parse_admin_ids(raw_admins)

        poll_timeout = int(os.environ.get("TELEGRAM_POLL_TIMEOUT_SECONDS", "10"))
        monitor_interval = int(os.environ.get("TELEGRAM_MONITOR_INTERVAL_SECONDS", "5"))
        live_refresh = int(os.environ.get("TELEGRAM_LIVE_REFRESH_SECONDS", "15"))
        return cls(
            bot_token=token,
            admin_ids=admin_ids,
            poll_timeout_seconds=max(1, min(poll_timeout, 50)),
            monitor_interval_seconds=max(2, min(monitor_interval, 60)),
            live_window_min_refresh_seconds=max(5, min(live_refresh, 300)),
        )


def assert_telegram_api_url(url: str) -> None:
    """Ensure `alert_worker` only ever talks to https://api.telegram.org."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise ValueError(f"Telegram client requires https scheme, got {parts.scheme!r}")
    if (parts.hostname or "").lower() != TELEGRAM_API_HOST:
        raise ValueError(f"alert_worker outbound host denied: {parts.hostname!r}")
    if parts.port not in (None, 443):
        raise ValueError(f"alert_worker outbound port denied: {parts.port!r}")
    if parts.username or parts.password:
        raise ValueError("userinfo in URL is forbidden")
