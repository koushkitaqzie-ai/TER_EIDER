import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

from app.core.constants import (
    Horizon,
    IngestKind,
    OrderSide,
    OrderType,
    PlanStatus,
)
from app.core.decimals import parse


class ApiModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        from_attributes=True,
    )


class Message(ApiModel):
    message: str


class ErrorBody(ApiModel):
    code: str
    message: str
    detail: dict[str, Any] = Field(default_factory=dict)


class DecimalFieldModel(ApiModel):
    @field_validator("*", mode="before")
    @classmethod
    def refuse_float(cls, value: object) -> object:
        if isinstance(value, float):
            raise ValueError("floating-point input is forbidden")
        return value


class LoginRequest(ApiModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=12, max_length=512)


class UserView(ApiModel):
    id: uuid.UUID
    email: str
    role: str


class LoginResponse(ApiModel):
    user: UserView
    csrf_token: str
    expires_at: datetime


class ExchangeView(ApiModel):
    code: str
    implemented: bool
    public_market_data_only: bool
    timeframes: list[str]
    max_candles_per_request: int | None = None
    message: str | None = None


class InstrumentView(DecimalFieldModel):
    id: uuid.UUID
    exchange_code: str
    symbol_internal: str
    symbol_external: str
    base_asset: str
    quote_asset: str
    tick_size: Decimal
    qty_step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    is_tradable: bool


class InstrumentSyncRequest(ApiModel):
    exchange_code: Literal["binance", "kraken", "coinbase"]


class DatasetCreate(ApiModel):
    name: str = Field(min_length=1, max_length=64)
    instrument_id: uuid.UUID
    timeframe: Literal["1m", "5m", "15m", "30m", "1h", "4h", "1d"]


class DatasetView(ApiModel):
    id: uuid.UUID
    name: str
    exchange_code: str
    symbol: str
    base_asset: str
    quote_asset: str
    timeframe: str
    source: str
    status: str
    row_count: int
    first_ts: datetime | None
    last_ts: datetime | None
    gap_count: int
    max_gap_bars: int
    checksum: str
    content_revision: int


class IngestJobCreate(ApiModel):
    dataset_id: uuid.UUID
    kind: IngestKind
    range_start: datetime | None = None
    range_end: datetime | None = None
    max_batches_per_run: int = Field(default=20, ge=1, le=500)
    priority: int = Field(default=100, ge=1, le=1000)

    @field_validator("kind")
    @classmethod
    def allowed_kind(cls, value: IngestKind) -> IngestKind:
        if value not in {
            IngestKind.BACKFILL,
            IngestKind.TAIL,
            IngestKind.RECONCILE,
        }:
            raise ValueError("this endpoint does not create sync jobs")
        return value


class WarmupRequest(ApiModel):
    """Queue deep history for one or more datasets of the caller."""

    dataset_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)
    history_bars: int = Field(default=1500, ge=120, le=20000)
    max_batches_per_run: int = Field(default=100, ge=1, le=500)
    priority: int = Field(default=10, ge=1, le=1000)
    range_end: datetime | None = None


class IngestJobView(ApiModel):
    id: uuid.UUID
    kind: str
    exchange_code: str
    dataset_id: uuid.UUID | None
    status: str
    priority: int
    range_start: datetime | None
    range_end: datetime | None
    cursor_ts: datetime | None
    max_batches_per_run: int
    batches_done: int
    candles_written: int
    attempts: int
    last_error: str | None
    note: str | None
    created_at: datetime
    updated_at: datetime


class BacktestRequest(DecimalFieldModel):
    dataset_id: uuid.UUID
    strategy_code: Literal[
        "trend_sma_cross",
        "mean_reversion_zscore",
        "breakout_donchian",
    ]
    strategy_version: Literal["1.0.0"] = "1.0.0"
    params: dict[str, Any] = Field(default_factory=dict)
    initial_cash: Decimal
    fee_bps: Decimal = Decimal("10")
    slippage_bps: Decimal = Decimal("5")
    allocation_pct: Decimal = Decimal("80")
    qty_step: Decimal = Decimal("0.00000001")

    @field_validator(
        "initial_cash",
        "fee_bps",
        "slippage_bps",
        "allocation_pct",
        "qty_step",
        mode="before",
    )
    @classmethod
    def decimal_input(cls, value: object) -> Decimal:
        return parse(value)

    @field_validator("initial_cash", "qty_step")
    @classmethod
    def positive(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("value must be positive")
        return value

    @field_validator(
        "fee_bps",
        "slippage_bps",
        "allocation_pct",
    )
    @classmethod
    def non_negative(cls, value: Decimal) -> Decimal:
        if value < 0:
            raise ValueError("value cannot be negative")
        return value


class BacktestView(ApiModel):
    id: uuid.UUID
    result_checksum: str
    final_equity: Decimal
    metrics: dict[str, Any]
    trades: list[dict[str, Any]]


class CalibrationCreate(ApiModel):
    backtest_run_id: uuid.UUID


class CalibrationView(ApiModel):
    id: uuid.UUID
    dataset_id: uuid.UUID
    symbol: str
    strategy_code: str
    strategy_version: str
    calibrated_through: datetime
    data_checksum: str
    trade_count: int
    avg_trade_return_pct: Decimal
    avg_bars_held: Decimal
    win_rate_pct: Decimal
    max_drawdown_pct: Decimal
    is_stale: bool


class PortfolioPolicyCreate(DecimalFieldModel):
    name: str = Field(min_length=1, max_length=64)
    horizon_share_pct: dict[str, str] = Field(
        default_factory=lambda: {
            "long": "20",
            "mid": "10",
            "short": "30",
            "ultra_short": "20",
        }
    )
    cash_reserve_pct: Decimal = Decimal("20")
    max_positions: int = Field(default=8, ge=1, le=100)
    max_asset_exposure_pct: Decimal = Decimal("20")
    max_cluster_exposure_pct: Decimal = Decimal("35")
    max_heat_pct: Decimal = Decimal("6")
    max_drawdown_pct: Decimal = Decimal("20")
    max_daily_loss_pct: Decimal = Decimal("5")
    min_trade_count: int = Field(default=20, ge=1)
    min_net_edge_bps: Decimal = Decimal("10")
    max_calibration_age_days: int = Field(
        default=90,
        ge=1,
        le=3650,
    )

    @field_validator(
        "cash_reserve_pct",
        "max_asset_exposure_pct",
        "max_cluster_exposure_pct",
        "max_heat_pct",
        "max_drawdown_pct",
        "max_daily_loss_pct",
        "min_net_edge_bps",
        mode="before",
    )
    @classmethod
    def decimal_input(cls, value: object) -> Decimal:
        return parse(value)

    @field_validator("horizon_share_pct")
    @classmethod
    def validate_horizons(
        cls,
        value: dict[str, str],
    ) -> dict[str, str]:
        required = {item.value for item in Horizon}
        if set(value) != required:
            raise ValueError(f"horizon_share_pct must contain exactly {sorted(required)}")
        parsed = {key: parse(raw, key) for key, raw in value.items()}
        if any(item < 0 for item in parsed.values()):
            raise ValueError("horizon shares cannot be negative")
        return {key: format(item, "f") for key, item in parsed.items()}


class PortfolioPolicyView(ApiModel):
    id: uuid.UUID
    name: str
    horizon_share_pct: dict[str, Any]
    cash_reserve_pct: Decimal
    max_positions: int
    max_asset_exposure_pct: Decimal
    max_cluster_exposure_pct: Decimal
    max_heat_pct: Decimal
    max_drawdown_pct: Decimal
    max_daily_loss_pct: Decimal
    min_trade_count: int
    min_net_edge_bps: Decimal
    max_calibration_age_days: int
    is_active: bool


class SimulationAccountCreate(DecimalFieldModel):
    name: str = Field(min_length=1, max_length=64)
    exchange_code: Literal["binance", "kraken", "coinbase"]
    quote_asset: str = Field(min_length=2, max_length=16)
    initial_balance: Decimal
    taker_fee_bps: int = Field(default=10, ge=0, le=1000)
    slippage_bps: int = Field(default=5, ge=0, le=1000)

    @field_validator("initial_balance", mode="before")
    @classmethod
    def decimal_input(cls, value: object) -> Decimal:
        value = parse(value, "initial_balance")
        if value <= 0:
            raise ValueError("initial_balance must be positive")
        return value


class SimulationAccountView(ApiModel):
    id: uuid.UUID
    name: str
    environment: str
    exchange_code: str
    quote_asset: str
    initial_balance: Decimal
    taker_fee_bps: int
    slippage_bps: int
    is_active: bool


class ManualOrderCreate(DecimalFieldModel):
    instrument_id: uuid.UUID
    client_order_id: str = Field(min_length=8, max_length=64)
    side: OrderSide
    order_type: OrderType
    quantity: Decimal
    limit_price: Decimal | None = None

    @field_validator("quantity", "limit_price", mode="before")
    @classmethod
    def decimal_input(
        cls,
        value: object,
    ) -> Decimal | None:
        if value is None:
            return None
        return parse(value)

    @field_validator("quantity")
    @classmethod
    def positive_quantity(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("quantity must be positive")
        return value


class OrderView(ApiModel):
    id: uuid.UUID
    account_id: uuid.UUID
    instrument_id: uuid.UUID
    environment: str
    client_order_id: str
    side: str
    order_type: str
    quantity: Decimal
    limit_price: Decimal | None
    status: str
    reject_reason: str | None
    filled_quantity: Decimal
    avg_fill_price: Decimal | None
    submitted_at: datetime | None
    resolved_at: datetime | None


class PlanLegCreate(DecimalFieldModel):
    dataset_id: uuid.UUID
    strategy_code: Literal[
        "trend_sma_cross",
        "mean_reversion_zscore",
        "breakout_donchian",
    ]
    strategy_version: Literal["1.0.0"] = "1.0.0"
    params: dict[str, Any] = Field(default_factory=dict)
    horizon: Horizon
    spread_bps: Decimal = Decimal("5")

    @field_validator("spread_bps", mode="before")
    @classmethod
    def decimal_input(cls, value: object) -> Decimal:
        value = parse(value)
        if value < 0:
            raise ValueError("spread_bps cannot be negative")
        return value


class PaperPlanCreate(DecimalFieldModel):
    account_id: uuid.UUID
    policy_id: uuid.UUID
    name: str = Field(min_length=1, max_length=64)
    timeframe: Literal["1m", "5m", "15m", "30m", "1h", "4h", "1d"]
    hypothesis: str = Field(min_length=10, max_length=1000)
    stop_loss_pct: Decimal
    risk_per_trade_pct: Decimal
    legs: list[PlanLegCreate] = Field(min_length=1, max_length=30)

    @field_validator(
        "stop_loss_pct",
        "risk_per_trade_pct",
        mode="before",
    )
    @classmethod
    def decimal_input(cls, value: object) -> Decimal:
        value = parse(value)
        if value <= 0:
            raise ValueError("value must be positive")
        return value


class PlanStatusChange(ApiModel):
    status: Literal[
        PlanStatus.RUNNING,
        PlanStatus.PAUSED,
        PlanStatus.STOPPED,
    ]
    reason: str = Field(min_length=3, max_length=256)


class PaperPlanView(ApiModel):
    id: uuid.UUID
    account_id: uuid.UUID
    policy_id: uuid.UUID
    name: str
    timeframe: str
    hypothesis: str
    stop_loss_pct: Decimal
    risk_per_trade_pct: Decimal
    status: str
    halt_reason: str | None
    created_at: datetime
    updated_at: datetime


class EquityView(ApiModel):
    equity: str
    quote_asset: str
    wallets: list[dict[str, Any]]
