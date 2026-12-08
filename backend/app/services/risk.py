from dataclasses import dataclass
from decimal import Decimal

from app.core.constants import RejectCode
from app.core.decimals import HUNDRED, ZERO


@dataclass(frozen=True)
class RiskPolicy:
    cash_reserve_pct: Decimal
    max_positions: int
    max_asset_exposure_pct: Decimal
    max_cluster_exposure_pct: Decimal
    max_heat_pct: Decimal
    max_drawdown_pct: Decimal
    max_daily_loss_pct: Decimal


@dataclass(frozen=True)
class PortfolioState:
    equity: Decimal
    cash: Decimal
    peak_equity: Decimal
    day_start_equity: Decimal
    exposure_by_asset: dict[str, Decimal]
    exposure_by_cluster: dict[str, Decimal]
    open_positions: int


@dataclass(frozen=True)
class RiskDecision:
    approved_quote: Decimal
    reject_code: RejectCode | None
    checks: dict[str, str]


def evaluate(
    state: PortfolioState,
    policy: RiskPolicy,
    symbol: str,
    cluster: str,
    requested_quote: Decimal,
    stop_distance_pct: Decimal,
) -> RiskDecision:
    checks: dict[str, str] = {}
    if state.equity <= ZERO:
        return RiskDecision(ZERO, RejectCode.INSUFFICIENT_CASH, checks)

    drawdown = (
        max((state.peak_equity - state.equity) / state.peak_equity * HUNDRED, ZERO)
        if state.peak_equity > ZERO
        else ZERO
    )
    day_loss = (
        max((state.day_start_equity - state.equity) / state.day_start_equity * HUNDRED, ZERO)
        if state.day_start_equity > ZERO
        else ZERO
    )
    checks["drawdown_pct"] = str(drawdown)
    checks["daily_loss_pct"] = str(day_loss)
    if drawdown >= policy.max_drawdown_pct:
        return RiskDecision(ZERO, RejectCode.DRAWDOWN_HALT, checks)
    if day_loss >= policy.max_daily_loss_pct:
        return RiskDecision(ZERO, RejectCode.DAILY_LOSS_HALT, checks)
    if state.open_positions >= policy.max_positions:
        return RiskDecision(ZERO, RejectCode.MAX_POSITIONS, checks)

    reserve = state.equity * policy.cash_reserve_pct / HUNDRED
    spendable_cash = max(state.cash - reserve, ZERO)
    base_asset = symbol.split("/")[0]
    asset_room = max(
        state.equity * policy.max_asset_exposure_pct / HUNDRED
        - state.exposure_by_asset.get(base_asset, ZERO),
        ZERO,
    )
    cluster_room = max(
        state.equity * policy.max_cluster_exposure_pct / HUNDRED
        - state.exposure_by_cluster.get(cluster, ZERO),
        ZERO,
    )
    current_heat = sum(state.exposure_by_asset.values(), ZERO) * stop_distance_pct / HUNDRED
    heat_room_money = max(state.equity * policy.max_heat_pct / HUNDRED - current_heat, ZERO)
    heat_position_room = heat_room_money / (stop_distance_pct / HUNDRED) if stop_distance_pct > ZERO else ZERO

    approved = min(requested_quote, spendable_cash, asset_room, cluster_room, heat_position_room)
    checks.update(
        {
            "requested_quote": str(requested_quote),
            "spendable_cash": str(spendable_cash),
            "asset_room": str(asset_room),
            "cluster_room": str(cluster_room),
            "heat_position_room": str(heat_position_room),
        }
    )
    if approved <= ZERO:
        if spendable_cash <= ZERO:
            code = RejectCode.INSUFFICIENT_CASH
        elif asset_room <= ZERO:
            code = RejectCode.ASSET_EXPOSURE
        elif cluster_room <= ZERO:
            code = RejectCode.CLUSTER_EXPOSURE
        else:
            code = RejectCode.PORTFOLIO_HEAT
        return RiskDecision(ZERO, code, checks)
    return RiskDecision(approved, None, checks)
