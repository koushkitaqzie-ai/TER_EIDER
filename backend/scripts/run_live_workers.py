"""Preflight and supervise a bounded PAPER-only run for GitHub Actions.

Secrets are read only from the process environment. Worker output is streamed
through a redactor before it reaches the Actions log; no raw output is persisted
as an artifact. The database must be an externally managed, persistent PostgreSQL
instance because hosted Actions runners are ephemeral.
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import os
import re
import signal
import sys
from collections.abc import Iterable

from sqlalchemy.engine import make_url

from app.bot.config import BotConfig, redact_secrets
from app.core.config import get_settings
from app.core.constants import LIVE_TRADING_SUPPORTED

WORKERS = ("feed", "engine", "alert")
BASE_WORKER_ENV = (
    "CTS_ENV",
    "CTS_LOG_LEVEL",
    "CTS_DATABASE_URL",
    "CTS_SECRET_KEY",
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "PYTHONPATH",
    "VIRTUAL_ENV",
)


def worker_environment(name: str, source: dict[str, str]) -> dict[str, str]:
    """Pass only required runtime settings; Telegram credentials go to alert only."""
    allowed = set(BASE_WORKER_ENV)
    if name == "alert":
        allowed.update(
            {
                "TELEGRAM_BOT_TOKEN",
                "TELEGRAM_ADMIN_IDS",
                "TELEGRAM_POLL_TIMEOUT_SECONDS",
                "TELEGRAM_MONITOR_INTERVAL_SECONDS",
                "TELEGRAM_LIVE_REFRESH_SECONDS",
            }
        )
    env = {key: value for key, value in source.items() if key in allowed}
    env["CTS_ROLE"] = name
    return env


def _secret_values() -> tuple[str, ...]:
    values = [
        os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        os.environ.get("CTS_SECRET_KEY", ""),
        os.environ.get("CTS_DATABASE_URL", ""),
    ]
    database_url = os.environ.get("CTS_DATABASE_URL", "")
    if database_url:
        try:
            parsed = make_url(database_url)
            values.extend((parsed.username or "", parsed.password or ""))
        except Exception:
            pass
    return tuple(value for value in values if len(value) >= 6)


def redact_line(line: str, secrets: Iterable[str], admin_ids: Iterable[int]) -> str:
    """Redact credentials and owner identifiers before emitting a worker log line."""
    safe = redact_secrets(line, tuple(secrets))
    safe = re.sub(
        r"(?i)postgres(?:ql)?(?:\+psycopg)?://[^\s\"'<>]+",
        "[REDACTED_DATABASE_URL]",
        safe,
    )
    safe = re.sub(
        r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
        "[REDACTED_ID]",
        safe,
    )
    for admin_id in admin_ids:
        safe = re.sub(rf"(?<!\d){admin_id}(?!\d)", "[REDACTED_ADMIN_ID]", safe)
    return safe.rstrip("\r\n")


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def preflight() -> tuple[BotConfig, tuple[str, ...]]:
    required = ("CTS_DATABASE_URL", "CTS_SECRET_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ADMIN_IDS")
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    if missing:
        raise ValueError("Required GitHub Environment secrets are missing: " + ", ".join(missing))

    settings = get_settings()
    if len(settings.secret_key) < 32:
        raise ValueError("CTS_SECRET_KEY must be at least 32 characters")
    if LIVE_TRADING_SUPPORTED is not False:
        raise ValueError("Safety lock failed: LIVE_TRADING_SUPPORTED must remain False")

    database_url = make_url(settings.database_url)
    if database_url.drivername not in {"postgresql+psycopg", "postgresql"}:
        raise ValueError("CTS_DATABASE_URL must point to PostgreSQL")
    if not database_url.host or not database_url.database or not database_url.username:
        raise ValueError("CTS_DATABASE_URL must include a PostgreSQL host, database, and username")
    sslmode = database_url.query.get("sslmode")
    if isinstance(sslmode, tuple):
        sslmode = sslmode[0] if sslmode else None
    if sslmode not in {"require", "verify-ca", "verify-full"} and not (
        _is_loopback_host(database_url.host) and sslmode in {None, "disable", "prefer"}
    ):
        raise ValueError("Remote CTS_DATABASE_URL must enable TLS with sslmode=require or stronger")

    # Refuse accidental exchange credentials even if someone adds them to the job.
    forbidden_prefixes = (
        "VAULT_",
        "AWS_SECRET",
        "AWS_ACCESS",
        "CTS_EXCHANGE_KEY",
        "CTS_API_KEY",
        "BINANCE_API",
        "KRAKEN_API",
        "COINBASE_API",
    )
    unexpected = sorted(name for name in os.environ if name.upper().startswith(forbidden_prefixes))
    if unexpected:
        raise ValueError(
            "Exchange/secret-store variables are forbidden in this PAPER job: " + ", ".join(unexpected)
        )

    config = BotConfig.from_env()
    return config, _secret_values()


async def _stream_worker_output(
    name: str, stream: asyncio.StreamReader, secrets: tuple[str, ...], ids: frozenset[int]
) -> None:
    while line := await stream.readline():
        safe = redact_line(line.decode("utf-8", errors="replace"), secrets, ids)
        if safe:
            print(f"[{name}] {safe}", flush=True)


async def run_sanitized_command(
    command: tuple[str, ...],
    *,
    env: dict[str, str],
    secrets: tuple[str, ...],
) -> int:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    assert process.stdout is not None
    output_task = asyncio.create_task(
        _stream_worker_output("migration", process.stdout, secrets, frozenset())
    )
    return_code = await process.wait()
    await output_task
    if return_code != 0:
        print(f"Database migration failed (exit {return_code}); sensitive connection details were redacted.")
    return return_code


async def run_migrations() -> int:
    # Do not require Telegram credentials for schema migration, and never pass
    # them to Alembic. Its output is redacted before reaching the Actions log.
    get_settings()  # Validate the configured CTS secret and database settings before migration.
    env = {
        key: value
        for key, value in os.environ.items()
        if key in set(BASE_WORKER_ENV) | {"PYTHONPATH", "VIRTUAL_ENV"}
    }
    return await run_sanitized_command(
        (sys.executable, "-m", "alembic", "upgrade", "head"),
        env=env,
        secrets=_secret_values(),
    )


async def run_workers(duration: int, config: BotConfig, secrets: tuple[str, ...]) -> int:
    ids = config.admin_ids
    processes: dict[str, asyncio.subprocess.Process] = {}
    output_tasks: list[asyncio.Task[None]] = []
    print(f"PAPER safety preflight passed; LIVE_TRADING_SUPPORTED=False; admins={len(ids)}", flush=True)
    print(f"Starting bounded worker window ({duration}s); PostgreSQL state is persistent.", flush=True)

    try:
        for name in WORKERS:
            env = worker_environment(name, dict(os.environ))
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                f"app.workers.{name}_worker",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
            processes[name] = process
            assert process.stdout is not None
            output_tasks.append(
                asyncio.create_task(_stream_worker_output(name, process.stdout, secrets, ids))
            )

        try:
            await asyncio.wait_for(
                asyncio.gather(*(p.wait() for p in processes.values())),
                timeout=duration,
            )
        except TimeoutError:
            # A bounded run is intentional: scheduled Actions runners are ephemeral.
            pass

        early_exits = {
            name: process.returncode for name, process in processes.items() if process.returncode is not None
        }
        if early_exits:
            print(
                "Worker exited before the requested window: "
                + ", ".join(f"{name} (exit {code})" for name, code in sorted(early_exits.items())),
                flush=True,
            )
            return 1
        print("All three workers remained running for the full bounded window.", flush=True)
        return 0
    finally:
        for process in processes.values():
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for name, process in processes.items():
            try:
                await asyncio.wait_for(process.wait(), timeout=15)
            except TimeoutError:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
            print(f"Stopped {name} worker (exit {process.returncode}).", flush=True)
        if output_tasks:
            await asyncio.gather(*output_tasks, return_exceptions=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=150)
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--migrate-only", action="store_true")
    args = parser.parse_args()
    if not 60 <= args.seconds <= 20400:
        raise SystemExit("--seconds must be between 60 and 20400")

    try:
        if args.migrate_only:
            result = asyncio.run(run_migrations())
            raise SystemExit(result)
        config, secrets = preflight()
        if args.preflight_only:
            print(f"Preflight passed; PostgreSQL configured; admins={len(config.admin_ids)}; PAPER only.")
            return
        result = asyncio.run(run_workers(args.seconds, config, secrets))
    except Exception as exc:
        # Do not include exception text here: libraries can include connection URLs.
        print(
            f"PAPER preflight/run failed ({type(exc).__name__}); see preceding sanitized diagnostics only.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    raise SystemExit(result)


if __name__ == "__main__":
    main()
