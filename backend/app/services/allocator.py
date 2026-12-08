from dataclasses import dataclass
from decimal import Decimal

from app.core.constants import RejectCode
from app.core.decimals import HUNDRED, ZERO
from app.services.risk import PortfolioState, RiskPolicy, evaluate
from app.services.scoring import ScoredOpportunity


@dataclass(frozen=True)
class Allocation:
    opportunity: ScoredOpportunity
    requested_quote: Decimal
    approved_quote: Decimal
    reject_code: RejectCode | None
    checks: dict[str, str]


def allocate(
    equity: Decimal,
    state: PortfolioState,
    ranked: list[ScoredOpportunity],
    policy: RiskPolicy,
    cluster_of: dict[str, str],
    risk_per_trade_pct: Decimal,
) -> list[Allocation]:
    if equity <= ZERO:
        return []
    mutable = state
    output: list[Allocation] = []
    for opportunity in ranked:
        if not opportunity.accepted:
            continue
        candidate = opportunity.candidate
        stop_pct = candidate.stop_distance_bps / Decimal("100")
        risk_money = equity * risk_per_trade_pct / HUNDRED
        requested = risk_money / (stop_pct / HUNDRED) if stop_pct > ZERO else ZERO
        cluster = cluster_of.get(candidate.symbol, candidate.symbol)
        decision = evaluate(mutable, policy, candidate.symbol, cluster, requested, stop_pct)
        output.append(
            Allocation(opportunity, requested, decision.approved_quote, decision.reject_code, decision.checks)
        )
        if decision.approved_quote > ZERO:
            asset = candidate.symbol.split("/")[0]
            assets = dict(mutable.exposure_by_asset)
            clusters = dict(mutable.exposure_by_cluster)
            assets[asset] = assets.get(asset, ZERO) + decision.approved_quote
            clusters[cluster] = clusters.get(cluster, ZERO) + decision.approved_quote
            mutable = PortfolioState(
                equity=mutable.equity,
                cash=mutable.cash - decision.approved_quote,
                peak_equity=mutable.peak_equity,
                day_start_equity=mutable.day_start_equity,
                exposure_by_asset=assets,
                exposure_by_cluster=clusters,
                open_positions=mutable.open_positions + 1,
            )
    return output
