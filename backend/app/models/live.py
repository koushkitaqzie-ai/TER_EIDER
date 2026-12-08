import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.constants import PlanStatus
from app.db.base import Base, TimestampMixin

VALUE = Numeric(38, 18)
PCT = Numeric(12, 6)


class PaperPlan(Base, TimestampMixin):
    __tablename__ = "paper_plans"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("simulation_accounts.id"), nullable=False
    )
    policy_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("portfolio_policies.id"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    hypothesis: Mapped[str] = mapped_column(String(1000), nullable=False)
    stop_loss_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False)
    risk_per_trade_pct: Mapped[Decimal] = mapped_column(PCT, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=PlanStatus.DRAFT.value)
    halt_reason: Mapped[str | None] = mapped_column(String(128))

    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_paper_plans_user_id_name"),)


class PaperPlanLeg(Base, TimestampMixin):
    __tablename__ = "paper_plan_legs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("paper_plans.id", ondelete="CASCADE"), nullable=False
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("market_datasets.id"), nullable=False
    )
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("instruments.id"), nullable=False
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    strategy_code: Mapped[str] = mapped_column(String(64), nullable=False)
    strategy_version: Mapped[str] = mapped_column(String(16), nullable=False)
    params: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    horizon: Mapped[str] = mapped_column(String(16), nullable=False)
    spread_bps: Mapped[Decimal] = mapped_column(PCT, nullable=False)

    __table_args__ = (
        UniqueConstraint("plan_id", "symbol", "strategy_code", name="uq_paper_plan_legs_identity"),
    )


class PlanCycle(Base, TimestampMixin):
    __tablename__ = "plan_cycles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("paper_plans.id", ondelete="CASCADE"), nullable=False
    )
    bar_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    note: Mapped[str | None] = mapped_column(String(256))
    summary: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("plan_id", "bar_ts", name="uq_plan_cycles_plan_id_bar_ts"),
        Index("ix_plan_cycles_plan_bar", "plan_id", "bar_ts"),
    )


class AccountEquityMark(Base, TimestampMixin):
    __tablename__ = "account_equity_marks"

    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("simulation_accounts.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    open_equity: Mapped[Decimal] = mapped_column(VALUE, nullable=False)
    high_equity: Mapped[Decimal] = mapped_column(VALUE, nullable=False)
    last_equity: Mapped[Decimal] = mapped_column(VALUE, nullable=False)
