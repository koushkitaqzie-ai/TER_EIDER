from decimal import Decimal

from app.services.risk import (
    PortfolioState,
    RiskPolicy,
    evaluate,
)


def test_drawdown_halts_new_risk() -> None:
    result = evaluate(
        PortfolioState(
            equity=Decimal("7000"),
            cash=Decimal("7000"),
            peak_equity=Decimal("10000"),
            day_start_equity=Decimal("7000"),
            exposure_by_asset={},
            exposure_by_cluster={},
            open_positions=0,
        ),
        RiskPolicy(
            cash_reserve_pct=Decimal("20"),
            max_positions=8,
            max_asset_exposure_pct=Decimal("20"),
            max_cluster_exposure_pct=Decimal("35"),
            max_heat_pct=Decimal("6"),
            max_drawdown_pct=Decimal("20"),
            max_daily_loss_pct=Decimal("5"),
        ),
        "BTC/USDT",
        "btc",
        Decimal("100"),
        Decimal("3"),
    )
    assert result.approved_quote == 0
    assert result.reject_code.value == "drawdown_halt"
