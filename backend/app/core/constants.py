"""Every constant that changes behaviour lives here, so a diff on this file is
a diff on the system's decisions."""

from decimal import Decimal
from enum import Enum
from typing import Final

APP_NAME: Final[str] = "CTS"
API_VERSION: Final[str] = "4.2.0"

# Engine versions are stamped on every stored result. Changing a number here
# means results produced before and after are not comparable.
BACKTEST_ENGINE_VERSION: Final[str] = "1.0.0"
PORTFOLIO_ENGINE_VERSION: Final[str] = "1.1.1"
INGEST_ENGINE_VERSION: Final[str] = "1.0.1"

# Rule 1. Nothing in this repository may set this to True.
LIVE_TRADING_SUPPORTED: Final[bool] = False

# Base capital for the first PAPER ("trial") account created by `make seed`.
# Simulated money only; it exists so the paper engine can size real orders.
DEFAULT_PAPER_INITIAL_BALANCE: Final[Decimal] = Decimal("50")
DEFAULT_PAPER_ACCOUNT_NAME: Final[str] = "PAPER-PILOT"


class Environment(str, Enum):
    DEMO = "demo"
    BACKTEST = "backtest"
    PAPER = "paper"
    TESTNET = "testnet"
    LIVE = "live"


IMPLEMENTED_ENVIRONMENTS: Final[frozenset[Environment]] = frozenset(
    {Environment.DEMO, Environment.BACKTEST, Environment.PAPER}
)


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(str, Enum):
    NEW = "new"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    UNKNOWN = "unknown"  # rule 7: a timeout lands here, never REJECTED


class DatasetStatus(str, Enum):
    ACTIVE = "active"
    QUARANTINED = "quarantined"


class IngestKind(str, Enum):
    INSTRUMENT_SYNC = "instrument_sync"
    BACKFILL = "backfill"
    TAIL = "tail"
    RECONCILE = "reconcile"


class IngestStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    BACKING_OFF = "backing_off"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PlanStatus(str, Enum):
    DRAFT = "draft"
    RUNNING = "running"
    PAUSED = "paused"
    HALTED = "halted"
    STOPPED = "stopped"


class Horizon(str, Enum):
    LONG = "long"
    MID = "mid"
    SHORT = "short"
    ULTRA_SHORT = "ultra_short"


# Proposed capital shares. Not final, and never read as a hard constant: the
# allocator reads them from the policy row. The remaining 20 percent is a cash
# reserve and is never allocated.
DEFAULT_HORIZON_SHARE_PCT: Final[dict[Horizon, str]] = {
    Horizon.LONG: "20",
    Horizon.MID: "10",
    Horizon.SHORT: "30",
    Horizon.ULTRA_SHORT: "20",
}
CASH_RESERVE_PCT: Final[str] = "20"


class Regime(str, Enum):
    TREND_UP = "trend_up"
    TREND_DOWN = "trend_down"
    RANGE = "range"
    HIGH_VOL = "high_vol"


class Family(str, Enum):
    TREND = "trend"
    MOMENTUM = "momentum"
    MEAN_REVERSION = "mean_reversion"
    BREAKOUT = "breakout"
    VOLATILITY = "volatility"
    EVENT = "event"
    HYBRID = "hybrid"


class RejectCode(str, Enum):
    INSUFFICIENT_TRADES = "insufficient_trades"
    STALE_CALIBRATION = "stale_calibration"
    CALIBRATION_TOO_OLD = "calibration_too_old"
    NO_CALIBRATION = "no_calibration"
    NEGATIVE_NET_EDGE = "negative_net_edge"
    REGIME_MISMATCH = "regime_mismatch"
    VOL_OUT_OF_BAND = "vol_out_of_band"
    MAX_POSITIONS = "max_positions"
    ASSET_EXPOSURE = "asset_exposure"
    CLUSTER_EXPOSURE = "cluster_exposure"
    PORTFOLIO_HEAT = "portfolio_heat"
    DRAWDOWN_HALT = "drawdown_halt"
    DAILY_LOSS_HALT = "daily_loss_halt"
    INSUFFICIENT_CASH = "insufficient_cash"
    BELOW_MIN_NOTIONAL = "below_min_notional"
    BELOW_MIN_QTY = "below_min_qty"
    STALE_QUOTE = "stale_quote"
    DATASET_QUARANTINED = "dataset_quarantined"


TIMEFRAME_SECONDS: Final[dict[str, int]] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

# A candle is treated as closed only this many seconds after its close time.
# Exchanges commit the bar a moment after the boundary; asking at exactly the
# boundary can return a bar that is still being finalised.
CLOSE_GRACE_SECONDS: Final[int] = 3

# The newest N bars may still be revised by the exchange. Inside this window a
# differing value replaces the stored one; outside it, the stored value wins
# and the difference is recorded as a conflict (rule 23).
FINALITY_BARS: Final[int] = 2

# Identical in the portfolio backtest and in the PAPER loop. Changing either
# changes regime labels and clusters, so both are versioned with the engine.
REGIME_LOOKBACK_BARS: Final[int] = 240
VOL_LOOKBACK_BARS: Final[int] = 60

MAX_QUOTE_AGE_SECONDS: Final[int] = 20
MAX_QUOTE_FUTURE_SECONDS: Final[int] = 5
INGEST_CLAIM_TTL_SECONDS: Final[int] = 600
MAX_CALIBRATION_AGE_DAYS_DEFAULT: Final[int] = 90

# Any numeric string from an exchange longer than this is refused outright,
# before Decimal sees it.
MAX_NUMERIC_CHARS: Final[int] = 40

# Reconciliation: more than this share of mismatched bars quarantines the
# dataset instead of silently repairing it.
RECONCILE_LOOKBACK_BARS: Final[int] = 500
RECONCILE_QUARANTINE_RATIO: Final[str] = "0.02"

SESSION_COOKIE: Final[str] = "cts_session"
CSRF_COOKIE: Final[str] = "cts_csrf"
CSRF_HEADER: Final[str] = "X-CSRF-Token"
