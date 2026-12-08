from datetime import UTC, datetime

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import (
    CurrentUser,
    DatabaseSession,
    ProtectedUser,
)
from app.core.constants import BACKTEST_ENGINE_VERSION
from app.core.errors import NotFoundError
from app.models.market import MarketDataset
from app.models.portfolio import StrategyCalibration
from app.models.research import BacktestRun
from app.schemas.base import (
    BacktestRequest,
    BacktestView,
    CalibrationCreate,
    CalibrationView,
)
from app.services import (
    backtest_engine,
    backtest_service,
    strategies,
)

router = APIRouter(prefix="/research", tags=["research"])


@router.get("/strategies")
async def strategy_catalogue(
    user: CurrentUser,
) -> list[dict]:
    del user
    return strategies.catalogue()


@router.post(
    "/backtests",
    response_model=BacktestView,
    status_code=201,
)
async def run_backtest(
    body: BacktestRequest,
    session: DatabaseSession,
    user: ProtectedUser,
) -> BacktestView:
    dataset = await session.get(
        MarketDataset,
        body.dataset_id,
    )
    if dataset is None or dataset.user_id != user.id:
        raise NotFoundError("dataset")

    bars = await backtest_service.load_bars(
        session,
        dataset.id,
    )
    strategy = strategies.build(
        body.strategy_code,
        body.strategy_version,
        body.params,
    )
    started = datetime.now(UTC)
    result = backtest_engine.run(
        bars,
        strategy,
        backtest_engine.BacktestConfig(
            initial_cash=body.initial_cash,
            fee_bps=body.fee_bps,
            slippage_bps=body.slippage_bps,
            allocation_pct=body.allocation_pct,
            qty_step=body.qty_step,
        ),
    )
    finished = datetime.now(UTC)

    run = BacktestRun(
        user_id=user.id,
        dataset_id=dataset.id,
        strategy_code=strategy.code,
        strategy_version=strategy.version,
        params=body.params,
        engine_version=BACKTEST_ENGINE_VERSION,
        input_checksum=dataset.checksum,
        result_checksum=result.checksum,
        started_at=started,
        finished_at=finished,
        initial_cash=body.initial_cash,
        final_equity=result.final_equity,
        metrics=result.metrics(),
        trades=[trade.as_dict() for trade in result.trades],
    )
    session.add(run)
    await session.commit()
    await session.refresh(run)
    return BacktestView(
        id=run.id,
        result_checksum=run.result_checksum,
        final_equity=run.final_equity,
        metrics=run.metrics,
        trades=run.trades,
    )


@router.get(
    "/backtests",
    response_model=list[BacktestView],
)
async def backtests(
    session: DatabaseSession,
    user: CurrentUser,
) -> list[BacktestView]:
    rows = list(
        (
            await session.execute(
                select(BacktestRun)
                .where(BacktestRun.user_id == user.id)
                .order_by(BacktestRun.created_at.desc())
                .limit(100)
            )
        ).scalars()
    )
    return [
        BacktestView(
            id=row.id,
            result_checksum=row.result_checksum,
            final_equity=row.final_equity,
            metrics=row.metrics,
            trades=row.trades,
        )
        for row in rows
    ]


@router.post(
    "/calibrations",
    response_model=CalibrationView,
    status_code=201,
)
async def create_calibration(
    body: CalibrationCreate,
    session: DatabaseSession,
    user: ProtectedUser,
) -> CalibrationView:
    run = await session.get(
        BacktestRun,
        body.backtest_run_id,
    )
    if run is None or run.user_id != user.id:
        raise NotFoundError("backtest run")
    dataset = await session.get(
        MarketDataset,
        run.dataset_id,
    )
    if dataset is None:
        raise NotFoundError("dataset")

    row = StrategyCalibration(
        user_id=user.id,
        dataset_id=dataset.id,
        symbol=dataset.symbol,
        strategy_code=run.strategy_code,
        strategy_version=run.strategy_version,
        params=run.params,
        calibrated_through=dataset.last_ts,
        data_checksum=run.input_checksum,
        trade_count=int(run.metrics.get("trade_count", 0)),
        avg_trade_return_pct=run.metrics.get(
            "avg_trade_return_pct",
            "0",
        ),
        avg_bars_held=run.metrics.get(
            "avg_bars_held",
            "0",
        ),
        win_rate_pct=run.metrics.get(
            "win_rate_pct",
            "0",
        ),
        max_drawdown_pct=run.metrics.get(
            "max_drawdown_pct",
            "0",
        ),
        is_stale=(run.input_checksum != dataset.checksum),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return CalibrationView.model_validate(row)


@router.get(
    "/calibrations",
    response_model=list[CalibrationView],
)
async def calibrations(
    session: DatabaseSession,
    user: CurrentUser,
) -> list[CalibrationView]:
    rows = list(
        (
            await session.execute(
                select(StrategyCalibration)
                .where(StrategyCalibration.user_id == user.id)
                .order_by(StrategyCalibration.created_at.desc())
                .limit(200)
            )
        ).scalars()
    )
    return [CalibrationView.model_validate(row) for row in rows]
