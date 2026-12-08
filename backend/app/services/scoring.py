from dataclasses import dataclass
from decimal import Decimal

from app.core.constants import RejectCode
from app.core.decimals import to_str


@dataclass(frozen=True)
class ScoringPolicy:
    min_trade_count: int
    min_net_edge_bps: Decimal


@dataclass(frozen=True)
class Candidate:
    symbol: str
    strategy_code: str
    strategy_version: str
    family: str
    horizon: str
    timeframe: str
    regime: str
    trade_count: int
    avg_trade_return_pct: Decimal
    avg_bars_held: Decimal
    calibration_checksum: str | None
    calibration_is_stale: bool
    realized_vol_bps: Decimal
    spread_bps: Decimal
    fee_bps: Decimal
    slippage_bps: Decimal
    stop_distance_bps: Decimal


@dataclass(frozen=True)
class ScoredOpportunity:
    candidate: Candidate
    gross_edge_bps: Decimal
    total_cost_bps: Decimal
    net_edge_bps: Decimal
    risk_adjusted_score: Decimal
    accepted: bool
    reject_code: RejectCode | None

    def as_dict(self) -> dict:
        return {
            "symbol": self.candidate.symbol,
            "strategy_code": self.candidate.strategy_code,
            "strategy_version": self.candidate.strategy_version,
            "family": self.candidate.family,
            "horizon": self.candidate.horizon,
            "timeframe": self.candidate.timeframe,
            "regime": self.candidate.regime,
            "trade_count": self.candidate.trade_count,
            "gross_edge_bps": to_str(self.gross_edge_bps),
            "total_cost_bps": to_str(self.total_cost_bps),
            "net_edge_bps": to_str(self.net_edge_bps),
            "risk_adjusted_score": to_str(self.risk_adjusted_score),
            "accepted": self.accepted,
            "reject_code": self.reject_code.value if self.reject_code else None,
        }


def score_candidate(candidate: Candidate, policy: ScoringPolicy) -> ScoredOpportunity:
    gross = candidate.avg_trade_return_pct * Decimal("100")
    costs = candidate.spread_bps + Decimal("2") * (candidate.fee_bps + candidate.slippage_bps)
    net = gross - costs
    reject: RejectCode | None = None
    if candidate.calibration_checksum is None:
        reject = RejectCode.NO_CALIBRATION
    elif candidate.calibration_is_stale:
        reject = RejectCode.STALE_CALIBRATION
    elif candidate.trade_count < policy.min_trade_count:
        reject = RejectCode.INSUFFICIENT_TRADES
    elif net < policy.min_net_edge_bps:
        reject = RejectCode.NEGATIVE_NET_EDGE

    denominator = max(candidate.realized_vol_bps, Decimal("1"))
    risk_adjusted = net / denominator
    return ScoredOpportunity(candidate, gross, costs, net, risk_adjusted, reject is None, reject)


def rank(opportunities: list[ScoredOpportunity]) -> list[ScoredOpportunity]:
    return sorted(
        opportunities,
        key=lambda item: (
            -item.risk_adjusted_score,
            -item.net_edge_bps,
            item.candidate.symbol,
            item.candidate.strategy_code,
        ),
    )
