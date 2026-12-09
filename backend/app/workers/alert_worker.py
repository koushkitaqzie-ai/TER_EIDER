"""CTS v4.2 Telegram Monitoring & Control Service (`alert_worker`).

Runs as the fourth isolated service alongside `api`, `feed`, and `engine`:
- Requires `CTS_ROLE=alert` and `LIVE_TRADING_SUPPORTED is False`.
- Single-instance execution enforced via PostgreSQL `pg_try_advisory_lock`.
- Outbound network strictly limited to `https://api.telegram.org`.
- Responds exclusively to numeric `TELEGRAM_ADMIN_IDS` in `private` chats.
- Resilient against Telegram/network outages: no exception is silently swallowed,
  all logs are secret-redacted, and unsent alerts remain queued in `sent_alerts`.
"""

import asyncio
import hashlib
import logging
import os
import signal
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from app.bot import monitor, watchlist
from app.bot.config import BotConfig, RedactingFilter, redact_secrets
from app.bot.handlers import BotRouter, build_router
from app.bot.telegram_client import TelegramClient, TelegramTransportError
from app.core.constants import LIVE_TRADING_SUPPORTED
from app.db.session import SessionFactory, engine
from app.models.bot import LiveWindowState

log = logging.getLogger("cts.alert")
ADVISORY_LOCK_KEY = 7_340_002
# Callbacks expire in ~30s and answers to hour-old presses/messages are pure
# noise — anything older than this (backlog accumulated while the window was
# down) is dropped instead of executed or acked.
STALE_UPDATE_SECONDS = 180
_stop = asyncio.Event()


def update_age_seconds(upd: dict[str, Any], now_ts: int) -> int | None:
    """Age of the event behind this update, in seconds (None when unknown)."""
    ts: object = None
    msg = upd.get("message")
    if isinstance(msg, dict):
        ts = msg.get("date")
    else:
        cq = upd.get("callback_query")
        if isinstance(cq, dict):
            cq_msg = cq.get("message")
            if isinstance(cq_msg, dict):
                ts = cq_msg.get("date")
    if not isinstance(ts, int):
        return None
    return now_ts - ts


def _require_role() -> None:
    if os.environ.get("CTS_ROLE") != "alert":
        raise SystemExit("alert_worker requires CTS_ROLE=alert")
    if LIVE_TRADING_SUPPORTED:
        raise SystemExit("alert_worker refuses to start when LIVE_TRADING_SUPPORTED is True")


async def _try_advisory_lock(connection: AsyncConnection) -> bool:
    result = await connection.execute(
        text("SELECT pg_try_advisory_lock(:key)"),
        {"key": ADVISORY_LOCK_KEY},
    )
    return bool(result.scalar_one())


async def _release_advisory_lock(connection: AsyncConnection) -> None:
    await connection.execute(
        text("SELECT pg_advisory_unlock(:key)"),
        {"key": ADVISORY_LOCK_KEY},
    )


async def _record_worker_error(
    session_factory: async_sessionmaker[AsyncSession],
    admin_ids: frozenset[int],
    summary: str,
) -> None:
    now = datetime.now(UTC)
    try:
        async with session_factory() as session:
            async with session.begin():
                # One push per distinct error per day: enqueue_alert
                # dedupes on (chat_id, dedupe_key), so a flapping worker
                # stays silent within the day while a new day — or a new
                # error text — re-notifies the admin chats.
                digest = hashlib.sha1(summary.encode("utf-8")).hexdigest()[:10]
                dedupe_key = f"worker_error:{now:%Y%m%d}:{digest}"
                for chat_id in sorted(admin_ids):
                    state = await monitor.ensure_chat_state(session, chat_id)
                    state.last_error_summary = summary[:500]
                    state.last_error_at = now
                    await monitor.enqueue_alert(
                        session,
                        chat_id=chat_id,
                        dedupe_key=dedupe_key,
                        category="error",
                        text_body=f"⚠️ worker error\n{summary[:400]}",
                    )
    except Exception:
        log.exception("failed to persist worker error summary")


async def run_monitor_tick(
    session_factory: async_sessionmaker[AsyncSession],
    tg: TelegramClient,
    config: BotConfig,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Execute one deterministic Monitor & Reporter cycle."""
    now = now or datetime.now(UTC)
    stats = {
        "fills_queued": 0,
        "critical_queued": 0,
        "equity_queued": 0,
        "scan5m_queued": 0,
        "sent": 0,
        "windows_updated": 0,
    }
    async with session_factory() as session:
        async with session.begin():
            await watchlist.ensure_default_watchlist(session)
            stats["fills_queued"] = await monitor.collect_fill_alerts(session, config.admin_ids)
            stats["critical_queued"] = await monitor.collect_critical_alerts(
                session, config.admin_ids, now=now
            )
            stats["equity_queued"] = await monitor.collect_daily_equity_marks(session, config.admin_ids)
            stats["scan5m_queued"] = await monitor.collect_5m_watchlist_report(
                session, config.admin_ids, now=now
            )

    async with session_factory() as session:
        async with session.begin():
            stats["sent"] = await monitor.flush_outbox(session, tg, bot_token=config.bot_token)
            stats["windows_updated"] = await monitor.refresh_active_live_windows(
                session,
                tg,
                min_interval_seconds=config.live_window_min_refresh_seconds,
                bot_token=config.bot_token,
                now=now,
            )
    return stats


async def poll_telegram_once(
    session_factory: async_sessionmaker[AsyncSession],
    tg: TelegramClient,
    router: BotRouter,
    config: BotConfig,
) -> tuple[int, bool]:
    """Poll `getUpdates` once using persistent `last_update_id` offset and dispatch.

    Returns `(handled_count, transport_ok)`.
    """
    async with session_factory() as session:
        async with session.begin():
            offsets: list[int] = []
            for chat_id in sorted(config.admin_ids):
                st = await monitor.ensure_chat_state(session, chat_id)
                offsets.append(st.last_update_id)
            next_offset = (max(offsets) + 1) if any(offsets) else None

    try:
        updates = await tg.get_updates(
            offset=next_offset,
            long_poll_seconds=config.poll_timeout_seconds,
        )
    except TelegramTransportError as exc:
        safe = redact_secrets(exc.message, (config.bot_token,))
        log.warning("telegram getUpdates failed: %s", safe)
        await _record_worker_error(session_factory, config.admin_ids, safe)
        return 0, False

    max_seen = (next_offset - 1) if next_offset else 0
    handled = 0
    now_ts = int(datetime.now(UTC).timestamp())

    for upd in updates:
        upd_id = int(upd.get("update_id", 0))
        if upd_id > max_seen:
            max_seen = upd_id
        age = update_age_seconds(upd, now_ts)
        if age is not None and age > STALE_UPDATE_SECONDS:
            # Backlog from a downtime gap: executing or acking it would only
            # produce expired-callback errors and confusing late replies.
            log.info("dropping stale update_id=%d age=%ds", upd_id, age)
            continue
        try:
            async with session_factory() as session:
                async with session.begin():
                    if await router.dispatch(session, tg, upd):
                        handled += 1
        except TelegramTransportError as exc:
            safe = redact_secrets(exc.message, (config.bot_token,))
            log.warning("handler transport failure update_id=%d err=%s", upd_id, safe)
            await _record_worker_error(session_factory, config.admin_ids, safe)
        except Exception as exc:
            safe = redact_secrets(f"{type(exc).__name__}: {exc}", (config.bot_token,))
            log.exception("unexpected error handling update_id=%d", upd_id)
            await _record_worker_error(session_factory, config.admin_ids, safe)

    now = datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            rows = list(
                (
                    await session.execute(
                        select(LiveWindowState).where(LiveWindowState.chat_id.in_(sorted(config.admin_ids)))
                    )
                )
                .scalars()
                .all()
            )
            for st in rows:
                if max_seen > st.last_update_id:
                    st.last_update_id = max_seen
                st.last_poll_at = now
    return handled, True


async def _monitor_loop(
    session_factory: async_sessionmaker[AsyncSession],
    tg: TelegramClient,
    config: BotConfig,
) -> None:
    while not _stop.is_set():
        try:
            await run_monitor_tick(session_factory, tg, config)
        except Exception as exc:
            safe = redact_secrets(f"{type(exc).__name__}: {exc}", (config.bot_token,))
            log.exception("monitor tick failed")
            await _record_worker_error(session_factory, config.admin_ids, safe)
        try:
            await asyncio.wait_for(_stop.wait(), timeout=config.monitor_interval_seconds)
        except TimeoutError:
            pass


async def _poll_loop(
    session_factory: async_sessionmaker[AsyncSession],
    tg: TelegramClient,
    router: BotRouter,
    config: BotConfig,
) -> None:
    consecutive_failures = 0
    while not _stop.is_set():
        try:
            _, ok = await poll_telegram_once(session_factory, tg, router, config)
            if ok:
                consecutive_failures = 0
            else:
                consecutive_failures = min(consecutive_failures + 1, 5)
                delay = min(2.0 * (2 ** (consecutive_failures - 1)), 30.0)
                try:
                    await asyncio.wait_for(_stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
        except Exception as exc:
            safe = redact_secrets(f"{type(exc).__name__}: {exc}", (config.bot_token,))
            log.exception("poll iteration failed")
            await _record_worker_error(session_factory, config.admin_ids, safe)
            try:
                await asyncio.wait_for(_stop.wait(), timeout=5.0)
            except TimeoutError:
                pass


def configure_logging(bot_token: str = "") -> None:
    root = logging.getLogger()
    root.setLevel(os.environ.get("CTS_LOG_LEVEL", "INFO"))
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        root.addHandler(handler)
    filt = RedactingFilter((bot_token,) if bot_token else ())
    for h in root.handlers:
        h.addFilter(filt)


async def main() -> None:
    _require_role()
    config = BotConfig.from_env()
    configure_logging(config.bot_token)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _stop.set)

    router = build_router(config.admin_ids)
    tg = TelegramClient(config.bot_token)

    async with engine.connect() as lock_connection:
        locked = await _try_advisory_lock(lock_connection)
        if not locked:
            await tg.aclose()
            raise SystemExit("another CTS alert_worker owns the advisory lock")

        log.info(
            "CTS alert_worker started admins=%d live_trading_supported=%s",
            len(config.admin_ids),
            LIVE_TRADING_SUPPORTED,
        )
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(_monitor_loop(SessionFactory, tg, config))
                group.create_task(_poll_loop(SessionFactory, tg, router, config))
        finally:
            await _release_advisory_lock(lock_connection)
            await tg.aclose()
            log.info("CTS alert_worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
