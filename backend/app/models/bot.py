import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class SentAlert(Base, TimestampMixin):
    """Idempotent ledger of alert/report deliveries to Telegram.

    Every event (fill, order rejection, cycle, daily equity mark, 5m watchlist
    report, critical alert) produces a deterministic `dedupe_key`. Once stored
    with `status == 'sent'`, the same `dedupe_key` is never sent again, even
    across container restarts. Failed network deliveries remain `'pending'` so
    the outbox flushes them on reconnect without loss or duplication.
    """

    __tablename__ = "sent_alerts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    text_body: Mapped[str] = mapped_column(Text, nullable=False)
    reply_markup: Mapped[dict | None] = mapped_column(JSONB)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(512))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("chat_id", "dedupe_key", name="uq_sent_alerts_chat_id_dedupe_key"),)


class WatchlistItem(Base, TimestampMixin):
    """User-managed symbol watchlist for 5-minute multi-horizon scanning."""

    __tablename__ = "watchlist_items"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    base_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    quote_asset: Mapped[str] = mapped_column(String(16), nullable=False, default="USDT")
    # kraken, not binance: GitHub-hosted runners carry US IPs and
    # api.binance.com answers them HTTP 451 — no market data ever.
    exchange_code: Mapped[str] = mapped_column(String(16), nullable=False, default="kraken")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False, default=100)

    __table_args__ = (UniqueConstraint("symbol", name="uq_watchlist_items_symbol"),)


class LiveWindowState(Base, TimestampMixin):
    """Per-admin Telegram bot state, live-trades monitor message, and preferences."""

    __tablename__ = "live_window_state"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    live_message_id: Mapped[int | None] = mapped_column(BigInteger)
    live_window_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_rendered_hash: Mapped[str | None] = mapped_column(String(64))
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    instant_trade_alerts: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    report_5m_mode: Mapped[str] = mapped_column(String(24), nullable=False, default="always")
    export_format: Mapped[str] = mapped_column(String(16), nullable=False, default="csv")
    # Display-only time preference: how timestamps are RENDERED in this chat's
    # bot messages ("utc" | "tehran" | "both"). Engine/DB/candle time stays UTC.
    display_tz: Mapped[str] = mapped_column(String(16), nullable=False, default="utc")

    # Periodic-report scheduling + content (REPORT-ONLY: these never touch
    # the trading cycle, candle ingestion, guards or PAPER execution).
    # interval: 1..10080 minutes; start: HH:MM anchor of the loop in UTC
    # (engine time is UTC by contract — the menu shows a Tehran conversion);
    # content: all_signals | new_signals | trades | events.
    report_interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    report_start_time: Mapped[str] = mapped_column(String(5), nullable=False, default="00:00")
    report_content: Mapped[str] = mapped_column(String(24), nullable=False, default="all_signals")
    report_paused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    awaiting_input: Mapped[str | None] = mapped_column(String(32))
    pending_payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    last_update_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_5m_slot: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_summary: Mapped[str | None] = mapped_column(String(512))
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
