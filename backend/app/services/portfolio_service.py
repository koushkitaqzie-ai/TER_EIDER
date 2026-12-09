from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from app.models.portfolio import PortfolioPolicy, StrategyCalibration
from app.services.risk import RiskPolicy
from app.services.scoring import ScoringPolicy


def scoring_policy_of(policy: PortfolioPolicy) -> ScoringPolicy:
    return ScoringPolicy(
        min_trade_count=policy.min_trade_count,
        min_net_edge_bps=policy.min_net_edge_bps,
    )


def risk_policy_of(policy: PortfolioPolicy) -> RiskPolicy:
    return RiskPolicy(
        cash_reserve_pct=policy.cash_reserve_pct,
        max_positions=policy.max_positions,
        max_asset_exposure_pct=policy.max_asset_exposure_pct,
        max_cluster_exposure_pct=policy.max_cluster_exposure_pct,
        max_heat_pct=policy.max_heat_pct,
        max_drawdown_pct=policy.max_drawdown_pct,
        max_daily_loss_pct=policy.max_daily_loss_pct,
    )


def calibration_too_old(
    calibration: StrategyCalibration, policy: PortfolioPolicy, now: datetime | None = None
) -> bool:
    now = now or datetime.now(UTC)
    return (now - calibration.calibrated_through).days > policy.max_calibration_age_days


async def latest_calibration(
    session,
    user_id,
    symbol: str,
    strategy_code: str,
    strategy_version: str,
    params: dict | None = None,
) -> StrategyCalibration | None:
    """Latest calibration row for a leg.

    `params` matches the JSONB column exactly when given: the scorer prices
    the edge from `avg_trade_return_pct`, so a row calibrated with different
    parameters (e.g. mean_reversion under the ultra plan vs the short plan)
    must not be served to this leg. Callers that pass no params keep the
    historical (params-agnostic) lookup.
    """
    stmt = (
        select(StrategyCalibration)
        .where(
            StrategyCalibration.user_id == user_id,
            StrategyCalibration.symbol == symbol,
            StrategyCalibration.strategy_code == strategy_code,
            StrategyCalibration.strategy_version == strategy_version,
        )
        .order_by(StrategyCalibration.created_at.desc())
        .limit(1)
    )
    if params is not None:
        stmt = stmt.where(StrategyCalibration.params == params)
    return (await session.execute(stmt)).scalar_one_or_none()


def validate_horizon_shares(policy: PortfolioPolicy) -> None:
    values = [Decimal(str(value)) for value in policy.horizon_share_pct.values()]
    if any(value < 0 for value in values):
        raise ValueError("horizon shares cannot be negative")
    if sum(values, Decimal("0")) + policy.cash_reserve_pct > Decimal("100"):
        raise ValueError("horizon shares plus cash reserve exceed 100 percent")
