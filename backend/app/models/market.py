import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.constants import DatasetStatus
from app.db.base import Base, TimestampMixin

PRICE = Numeric(38, 18)
QTY = Numeric(38, 18)


class MarketDataset(Base, TimestampMixin):
    """A named, checksummed series of candles. Everything downstream (backtest,
    calibration, paper plan) points at a dataset, never at raw candles."""

    __tablename__ = "market_datasets"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)

    exchange_code: Mapped[str] = mapped_column(String(16), nullable=False)
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    base_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    quote_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    instrument_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("exchange_instruments.id")
    )

    status: Mapped[str] = mapped_column(String(16), nullable=False, default=DatasetStatus.ACTIVE.value)
    row_count: Mapped[int] = mapped_column(nullable=False, default=0)
    first_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_ts: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    gap_count: Mapped[int] = mapped_column(nullable=False, default=0)
    max_gap_bars: Mapped[int] = mapped_column(nullable=False, default=0)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    content_revision: Mapped[int] = mapped_column(nullable=False, default=1)
    last_ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_market_datasets_user_id_name"),
        Index("ix_market_datasets_feed", "exchange_code", "symbol", "timeframe"),
    )


class MarketCandle(Base):
    """Closed candles only. Rule 22: a row here has survived drop_unclosed, so
    it is never a forming bar."""

    __tablename__ = "market_candles"

    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("market_datasets.id", ondelete="CASCADE"), primary_key=True
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    open: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    high: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    low: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    close: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    volume: Mapped[Decimal] = mapped_column(QTY, nullable=False)

    __table_args__ = (
        CheckConstraint("high >= low", name="high_ge_low"),
        CheckConstraint("open > 0 AND high > 0 AND low > 0 AND close > 0", name="prices_positive"),
        CheckConstraint("volume >= 0", name="volume_non_negative"),
    )
