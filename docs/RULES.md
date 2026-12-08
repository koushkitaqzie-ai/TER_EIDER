# CTS v4.2 — Architectural & Financial Rules (`RULES.md`)

This document summarises the mandatory architectural, financial, and operational
invariants enforced by CTS v4.2 across `demo`, `backtest`, and `paper`.

## 1. Execution & Safety Boundaries

1. **No Live Trading (`LIVE_TRADING_SUPPORTED = False`)**: Nothing in this
   repository signs an exchange request, stores an exchange API key, or places a
   real-money order. Implemented environments are strictly `demo`, `backtest`,
   and `paper`.
2. **Server-Owned Environment**: No API request schema accepts an `environment`
   field. The environment is an immutable property of the `SimulationAccount`.
3. **Strict Role Separation**:
   - `CTS_ROLE=api`: FastAPI HTTP service, internal network only, zero outbound internet.
   - `CTS_ROLE=engine`: Deterministic decision cycles, internal network only, zero outbound internet, single-instance via PostgreSQL advisory lock (`7_340_001`).
   - `CTS_ROLE=feed`: Public market-data ingestion only (`GET` only, allow-listed endpoints in `app/core/net_policy.py`), refuses startup if any credential/vault env var is present.
   - `CTS_ROLE=alert`: Isolated Telegram reporting & confirmed plan-control worker (`alert_worker`), connected only to `internal` DB and `https://api.telegram.org` (`telegram_egress`), single-instance via PostgreSQL advisory lock (`7_340_002`).

## 2. Numerical & Accounting Precision

4. **`Decimal` Only — Never `float`**: All prices, quantities, fees, slippage,
   notional values, PnL, and drawdown percentages use `Decimal` under the shared
   34-digit `ROUND_HALF_EVEN` context (`app/core/decimals.py`). Floating-point
   inputs in API payloads or formatting helpers are rejected outright.
5. **Conservative Quantisation (`quantize_down`)**: Order quantities are floored
   to `qty_step` against the trader, and validated against venue `min_qty` and
   `min_notional`.
6. **Net-of-Cost Scoring**: Opportunity edge is evaluated net of spread, round-trip
   taker fees (`2 * fee_bps`), and round-trip slippage (`2 * slippage_bps`).
7. **Cash Reserve Invariant**: The portfolio policy's `cash_reserve_pct` (default
   `20%`) is never allocated to positions.

## 3. Order Lifecycle, Idempotency & Data Integrity

8. **Unique `client_order_id` per Account**: Submitting the same
   `(account_id, client_order_id)` twice returns the existing `Order` without
   double execution.
9. **Timeouts Land in `UNKNOWN`, Never `REJECTED`**: Ambiguous outcomes are
   marked `UNKNOWN` until reconciled.
10. **Closed Candles Only (`drop_unclosed`)**: Forming candles are dropped using
    `CLOSE_GRACE_SECONDS`. Neither `backtest` nor `paper` ever decides on an
    unclosed bar.
11. **Finality Window & Conflict Auditing**: Settled candles outside
    `FINALITY_BARS` are never silently overwritten; discrepancies are logged to
    `data_conflicts`, and `reconcile_dataset` quarantines any `MarketDataset`
    whose missing + mismatched ratio exceeds `RECONCILE_QUARANTINE_RATIO` (`2%`).
12. **Backtest / Paper Determinism**: Given identical closed candle series and
    parameters, `backtest_engine` and `live_loop` produce identical signals and
    deterministic SHA-256 checksums.
13. **Full Auditability**: Every decision (accepted, skipped, or rejected with
    explicit `RejectCode`) is recorded in `decision_records`, and every human
    state change is recorded in `audit_logs`.
