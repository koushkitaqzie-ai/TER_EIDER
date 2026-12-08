import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.constants import CASH_RESERVE_PCT, DEFAULT_HORIZON_SHARE_PCT
from app.db.base import Base, TimestampMixin

PCT = Numeric(12, 6)
VALUE = Numeric(38, 18)


class PortfolioPolicy(Base, TimestampMixin):
    __tablename__ = "portfolio_policies"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)

    horizon_share_pct: Mapped[dict] = mapped_column(
        JSONB, nullable=False, default=lambda: {k.value: v for k, v in DEFAULT_HORIZON_SHARE_PCT.items()}
    )
    cash_reserve_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal(CASH_RESERVE_PCT))

    max_positions: Mapped[int] = mapped_column(nullable=False, default=8)
    max_asset_exposure_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal("20"))
    max_cluster_exposure_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal("35"))
    max_heat_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal("6"))
    max_drawdown_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal("20"))
    max_daily_loss_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal("5"))

    min_trade_count: Mapped[int] = mapped_column(nullable=False, default=20)
    min_net_edge_bps: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal("10"))
    max_calibration_age_days: Mapped[int] = mapped_column(nullable=False, default=90)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_portfolio_policies_user_id_name"),)


class StrategyCalibration(Base, TimestampMixin):
    __tablename__ = "strategy_calibrations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("market_datasets.id", ondelete="CASCADE"), nullable=False
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_version: Mapped[str] = mapped_column(String(16), nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    calibrated_through: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    data_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    trade_count: Mapped[int] = mapped_column(nullable=False)
    avg_trade_return_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False)
    avg_bars_held: Mapped[Decimal] = mapped_column(VALUE, nullable=False)
    win_rate_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal("0"))
    max_drawdown_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False, default=Decimal("0"))
    is_stale: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        UniqueConstraint(
            "dataset_id",
            "strategy_code",
            "strategy_version",
            "data_checksum",
            name="uq_strategy_calibrations_identity",
        ),
    )
