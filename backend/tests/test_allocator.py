from decimal import Decimal

from app.services.allocator import allocate
from app.services.risk import (
    PortfolioState,
    RiskPolicy,
)
from app.services.scoring import (
    ScoredOpportunity,
)
from tests.test_scoring import candidate


def opportunity() -> ScoredOpportunity:
    return ScoredOpportunity(
        candidate=candidate(),
        gross_edge_bps=Decimal("100"),
        total_cost_bps=Decimal("35"),
        net_edge_bps=Decimal("65"),
        risk_adjusted_score=Decimal("0.65"),
        accepted=True,
        reject_code=None,
    )


def test_cash_reserve_is_never_allocated() -> None:
    allocations = allocate(
        equity=Decimal("10000"),
        state=PortfolioState(
            equity=Decimal("10000"),
            cash=Decimal("2500"),
            peak_equity=Decimal("10000"),
            day_start_equity=Decimal("10000"),
            exposure_by_asset={},
            exposure_by_cluster={},
            open_positions=0,
        ),
        ranked=[opportunity()],
        policy=RiskPolicy(
            cash_reserve_pct=Decimal("20"),
            max_positions=8,
            max_asset_exposure_pct=Decimal("100"),
            max_cluster_exposure_pct=Decimal("100"),
            max_heat_pct=Decimal("100"),
            max_drawdown_pct=Decimal("20"),
            max_daily_loss_pct=Decimal("5"),
        ),
        cluster_of={"BTC/USDT": "btc"},
        risk_per_trade_pct=Decimal("1"),
    )
    assert allocations[0].approved_quote <= Decimal("500")
