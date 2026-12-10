import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.constants import OrderStatus
from app.db.base import Base, TimestampMixin

PRICE = Numeric(38, 18)
QTY = Numeric(38, 18)


class SimulationAccount(Base, TimestampMixin):
    __tablename__ = "simulation_accounts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    exchange_code: Mapped[str] = mapped_column(String(16), nullable=False)
    quote_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    initial_balance: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    taker_fee_bps: Mapped[int] = mapped_column(nullable=False, default=10)
    slippage_bps: Mapped[int] = mapped_column(nullable=False, default=5)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)

    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_simulation_accounts_user_id_name"),
        CheckConstraint("initial_balance > 0", name="initial_balance_positive"),
        CheckConstraint("taker_fee_bps >= 0 AND slippage_bps >= 0", name="costs_non_negative"),
    )


class Instrument(Base, TimestampMixin):
    __tablename__ = "instruments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("simulation_accounts.id", ondelete="CASCADE"), nullable=False
    )
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)
    base_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    quote_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    tick_size: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    qty_step: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    min_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    min_notional: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)

    __table_args__ = (
        UniqueConstraint("account_id", "symbol", name="uq_instruments_account_id_symbol"),
        CheckConstraint("tick_size > 0 AND qty_step > 0", name="instrument_steps_positive"),
    )


class Wallet(Base, TimestampMixin):
    __tablename__ = "wallets"

    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("simulation_accounts.id", ondelete="CASCADE"), primary_key=True
    )
    asset: Mapped[str] = mapped_column(String(16), primary_key=True)
    available: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    locked: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))

    __table_args__ = (CheckConstraint("available >= 0 AND locked >= 0", name="wallet_balances_non_negative"),)


class Order(Base, TimestampMixin):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("simulation_accounts.id", ondelete="CASCADE"), nullable=False
    )
    instrument_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("instruments.id"), nullable=False
    )
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    client_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Attribution: which paper plan submitted this order (None = legacy rows
    # from before attribution existed). Plain UUID on purpose — no FK — so a
    # fresh database (0001 create_all) and an upgraded one (0005 ALTER) stay
    # schema-identical, and deleting a plan can never touch order history.
    plan_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    limit_price: Mapped[Decimal | None] = mapped_column(PRICE)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default=OrderStatus.NEW.value)
    reject_reason: Mapped[str | None] = mapped_column(String(64))
    filled_quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=Decimal("0"))
    avg_fill_price: Mapped[Decimal | None] = mapped_column(PRICE)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("account_id", "client_order_id", name="uq_orders_account_id_client_order_id"),
        CheckConstraint("quantity > 0", name="order_quantity_positive"),
        CheckConstraint(
            "filled_quantity >= 0 AND filled_quantity <= quantity", name="order_fill_within_quantity"
        ),
        Index("ix_orders_account_status", "account_id", "status"),
    )


class Fill(Base, TimestampMixin):
    __tablename__ = "fills"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True
    )
    quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    price: Mapped[Decimal] = mapped_column(PRICE, nullable=False)
    fee_asset: Mapped[str] = mapped_column(String(16), nullable=False)
    fee_quantity: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("quantity > 0 AND price > 0 AND fee_quantity >= 0", name="fill_values_valid"),
    )


class DecisionRecord(Base, TimestampMixin):
    """Full decision trace, including holds, skips and rejected orders."""

    __tablename__ = "decision_records"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("simulation_accounts.id", ondelete="CASCADE"), nullable=False
    )
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    __table_args__ = (Index("ix_decision_records_account_created", "account_id", "created_at"),)
