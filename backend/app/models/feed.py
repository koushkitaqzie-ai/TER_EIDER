import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.constants import IngestStatus
from app.db.base import Base, TimestampMixin

PRICE = Numeric(38, 18)
QTY = Numeric(38, 18)


class ExchangeInstrument(Base, TimestampMixin):
    """The venue's own listing: tick size, lot step, minimums. Simulated fills
    quantise against this, so a simulated order is one the venue would accept."""

    __tablename__ = "exchange_instruments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    exchange_code: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol_internal: Mapped[str] = mapped_column(String(32), nullable=False)
    symbol_external: Mapped[str] = mapped_column(String(32), nullable=False)
    base_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    quote_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    tick_size: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    qty_step: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    min_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    min_notional: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    is_tradable: Mapped[bool] = mapped_column(nullable=False, default=True)

    __table_args__ = (
        UniqueConstraint(
            "exchange_code", "symbol_external", name="uq_exchange_instruments_exchange_code_symbol_external"
        ),
        Index("ix_exchange_instruments_internal", "exchange_code", "symbol_internal"),
        CheckConstraint("tick_size > 0 AND qty_step > 0", name="steps_positive"),
    )


class IngestJob(Base, TimestampMixin):
    __tablename__ = "ingest_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    exchange_code: Mapped[str] = mapped_column(String(16), nullable=False)
    instrument_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("exchange_instruments.id")
    )
    dataset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("market_datasets.id", ondelete="CASCADE")
    )

    status: Mapped[str] = mapped_column(String(16), nullable=False, default=IngestStatus.PENDING.value)
    priority: Mapped[int] = mapped_column(nullable=False, default=100)
    range_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    range_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursor_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    max_batches_per_run: Mapped[int] = mapped_column(nullable=False, default=20)
    batches_done: Mapped[int] = mapped_column(nullable=False, default=0)
    candles_written: Mapped[int] = mapped_column(nullable=False, default=0)
    attempts: Mapped[int] = mapped_column(nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(String(512))
    note: Mapped[str | None] = mapped_column(String(256))

    claimed_by: Mapped[str | None] = mapped_column(String(128))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_ingest_jobs_queue", "status", "not_before", "priority"),
        Index("ix_ingest_jobs_claim_ttl", "status", "claimed_at"),
    )


class IngestBatch(Base, TimestampMixin):
    """One HTTP response, recorded. Rule 25: every candle in the database can be
    traced back to the exact request that produced it."""

    __tablename__ = "ingest_batches"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ingest_jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("market_datasets.id", ondelete="CASCADE"), nullable=False
    )
    requested_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requested_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received: Mapped[int] = mapped_column(nullable=False, default=0)
    stored: Mapped[int] = mapped_column(nullable=False, default=0)
    duplicates: Mapped[int] = mapped_column(nullable=False, default=0)
    conflicts: Mapped[int] = mapped_column(nullable=False, default=0)
    response_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    engine_version: Mapped[str] = mapped_column(String(16), nullable=False)
    first_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DataConflict(Base, TimestampMixin):
    __tablename__ = "data_conflicts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("market_datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolution: Mapped[str] = mapped_column(String(40), nullable=False)
    stored: Mapped[dict] = mapped_column(JSONB, nullable=False)
    received: Mapped[dict] = mapped_column(JSONB, nullable=False)


class ReconciliationRun(Base, TimestampMixin):
    __tablename__ = "reconciliation_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("market_datasets.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    action: Mapped[str] = mapped_column(String(24), nullable=False, default="none")
    lookback_bars: Mapped[int] = mapped_column(nullable=False)
    checked: Mapped[int] = mapped_column(nullable=False, default=0)
    missing: Mapped[int] = mapped_column(nullable=False, default=0)
    mismatched: Mapped[int] = mapped_column(nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(String(512))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LiveQuote(Base, TimestampMixin):
    """The newest public top-of-book per symbol. One row per symbol: history is
    not kept, because a stale quote must never be reachable by accident."""

    __tablename__ = "live_quotes"

    exchange_code: Mapped[str] = mapped_column(String(16), primary_key=True)
    symbol_internal: Mapped[str] = mapped_column(String(32), primary_key=True)
    bid: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    ask: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    mid: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (CheckConstraint("ask > bid AND bid > 0", name="book_not_crossed"),)
