import hashlib
import json
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.core.constants import REGIME_LOOKBACK_BARS, VOL_LOOKBACK_BARS
from app.core.decimals import ZERO
from app.models.live import PaperPlanLeg
from app.services import (
    backtest_service,
    clustering,
    portfolio_service,
    scoring,
    strategies,
)
from app.services import (
    indicators as ind,
)
from app.services.backtest_engine import BarWindow
from app.services.calibration import family_of
from app.services.regime import RegimeDetector


async def decisions_at_bar(session, plan, policy, bar_ts: datetime):
    legs = list(
        (
            await session.execute(
                select(PaperPlanLeg)
                .where(PaperPlanLeg.plan_id == plan.id)
                .order_by(PaperPlanLeg.symbol, PaperPlanLeg.strategy_code)
            )
        )
        .scalars()
        .all()
    )
    histories = {}
    ready = []
    for leg in legs:
        strategy = strategies.build(leg.strategy_code, leg.strategy_version, leg.params)
        need = max(strategy.warmup(), REGIME_LOOKBACK_BARS, VOL_LOOKBACK_BARS + 1)
        bars = await backtest_service.load_recent_bars(session, leg.dataset_id, bar_ts, need)
        if len(bars) == need and bars[-1].ts == bar_ts:
            histories[leg.symbol] = bars
            ready.append(leg)

    cluster_of = clustering.clusters_from_closes(
        {symbol: [bar.close for bar in bars] for symbol, bars in histories.items()},
        REGIME_LOOKBACK_BARS,
    )
    output = []
    for leg in ready:
        strategy = strategies.build(leg.strategy_code, leg.strategy_version, leg.params)
        bars = histories[leg.symbol]
        signal = strategy.decide(BarWindow.at_end(bars), False)
        if signal.value != "enter_long":
            continue
        closes = [bar.close for bar in bars]
        regime = RegimeDetector().replay(closes[-REGIME_LOOKBACK_BARS:]).regime.value
        calibration = await portfolio_service.latest_calibration(
            session,
            plan.user_id,
            leg.symbol,
            strategy.code,
            strategy.version,
            leg.params,
        )
        candidate = scoring.Candidate(
            symbol=leg.symbol,
            strategy_code=strategy.code,
            strategy_version=strategy.version,
            family=family_of(strategy.code),
            horizon=strategy.horizon,
            timeframe=plan.timeframe,
            regime=regime,
            trade_count=calibration.trade_count if calibration else 0,
            avg_trade_return_pct=(calibration.avg_trade_return_pct if calibration else ZERO),
            avg_bars_held=calibration.avg_bars_held if calibration else ZERO,
            calibration_checksum=calibration.data_checksum if calibration else None,
            calibration_is_stale=(
                calibration.is_stale or portfolio_service.calibration_too_old(calibration, policy, bar_ts)
            )
            if calibration
            else False,
            realized_vol_bps=ind.realized_vol_bps(closes[-(VOL_LOOKBACK_BARS + 1) :]),
            spread_bps=leg.spread_bps,
            fee_bps=Decimal("10"),
            slippage_bps=Decimal("5"),
            stop_distance_bps=plan.stop_loss_pct * Decimal("100"),
        )
        scored = scoring.score_candidate(candidate, portfolio_service.scoring_policy_of(policy))
        output.append(
            (
                leg.symbol,
                "accepted" if scored.accepted else "rejected",
                regime,
                cluster_of.get(leg.symbol, leg.symbol),
            )
        )
    return sorted(output)


def result_checksum(decisions: list[dict]) -> str:
    return hashlib.sha256(json.dumps(decisions, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
