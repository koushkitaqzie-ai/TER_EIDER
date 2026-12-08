import uuid

from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import (
    CurrentUser,
    DatabaseSession,
    ProtectedUser,
)
from app.core.constants import (
    Environment,
    PlanStatus,
)
from app.core.errors import (
    ConflictError,
    NotFoundError,
)
from app.models.audit import AuditLog
from app.models.feed import ExchangeInstrument
from app.models.live import (
    PaperPlan,
    PaperPlanLeg,
    PlanCycle,
)
from app.models.market import MarketDataset
from app.models.portfolio import PortfolioPolicy
from app.models.simulation import (
    SimulationAccount,
    Wallet,
)
from app.schemas.base import (
    EquityView,
    PaperPlanCreate,
    PaperPlanView,
    PlanStatusChange,
    SimulationAccountCreate,
    SimulationAccountView,
)
from app.services import (
    paper_service,
    strategies,
)

router = APIRouter(prefix="/paper", tags=["paper"])


@router.post(
    "/accounts",
    response_model=SimulationAccountView,
    status_code=201,
)
async def create_account(
    body: SimulationAccountCreate,
    session: DatabaseSession,
    user: ProtectedUser,
) -> SimulationAccountView:
    row = SimulationAccount(
        user_id=user.id,
        name=body.name,
        environment=Environment.PAPER.value,
        exchange_code=body.exchange_code,
        quote_asset=body.quote_asset.upper(),
        initial_balance=body.initial_balance,
        taker_fee_bps=body.taker_fee_bps,
        slippage_bps=body.slippage_bps,
    )
    session.add(row)
    await session.flush()
    session.add(
        Wallet(
            account_id=row.id,
            asset=row.quote_asset,
            available=row.initial_balance,
            locked=0,
        )
    )
    await session.commit()
    await session.refresh(row)
    return SimulationAccountView.model_validate(row)


@router.get(
    "/accounts",
    response_model=list[SimulationAccountView],
)
async def accounts(
    session: DatabaseSession,
    user: CurrentUser,
) -> list[SimulationAccountView]:
    rows = list(
        (
            await session.execute(
                select(SimulationAccount).where(
                    SimulationAccount.user_id == user.id,
                    SimulationAccount.environment == Environment.PAPER.value,
                )
            )
        ).scalars()
    )
    return [SimulationAccountView.model_validate(row) for row in rows]


@router.get(
    "/accounts/{account_id}/equity",
    response_model=EquityView,
)
async def account_equity(
    account_id: uuid.UUID,
    session: DatabaseSession,
    user: CurrentUser,
) -> EquityView:
    account = await session.get(
        SimulationAccount,
        account_id,
    )
    if account is None or account.user_id != user.id or account.environment != Environment.PAPER.value:
        raise NotFoundError("paper account")
    return EquityView(
        **await paper_service.account_equity_live(
            session,
            account,
        )
    )


@router.post(
    "/plans",
    response_model=PaperPlanView,
    status_code=201,
)
async def create_plan(
    body: PaperPlanCreate,
    session: DatabaseSession,
    user: ProtectedUser,
) -> PaperPlanView:
    account = await session.get(
        SimulationAccount,
        body.account_id,
    )
    if account is None or account.user_id != user.id or account.environment != Environment.PAPER.value:
        raise NotFoundError("paper account")

    policy = await session.get(
        PortfolioPolicy,
        body.policy_id,
    )
    if policy is None or policy.user_id != user.id:
        raise NotFoundError("portfolio policy")

    plan = PaperPlan(
        user_id=user.id,
        account_id=account.id,
        policy_id=policy.id,
        name=body.name,
        timeframe=body.timeframe,
        hypothesis=body.hypothesis,
        stop_loss_pct=body.stop_loss_pct,
        risk_per_trade_pct=body.risk_per_trade_pct,
        status=PlanStatus.DRAFT.value,
    )
    session.add(plan)
    await session.flush()

    seen: set[tuple[str, str]] = set()
    for input_leg in body.legs:
        dataset = await session.get(
            MarketDataset,
            input_leg.dataset_id,
        )
        if dataset is None or dataset.user_id != user.id:
            raise NotFoundError("dataset")
        if dataset.timeframe != body.timeframe:
            raise ConflictError(
                code="timeframe_mismatch",
                message=(f"dataset {dataset.name} uses {dataset.timeframe}, plan uses {body.timeframe}"),
            )
        if dataset.exchange_code != account.exchange_code:
            raise ConflictError(
                code="exchange_mismatch",
                message="dataset and account exchanges differ",
            )
        if dataset.instrument_id is None:
            raise ConflictError(
                code="dataset_has_no_instrument",
                message="dataset is not linked to an instrument",
            )

        strategy = strategies.build(
            input_leg.strategy_code,
            input_leg.strategy_version,
            input_leg.params,
        )
        if strategy.horizon != input_leg.horizon.value:
            raise ConflictError(
                code="strategy_horizon_mismatch",
                message=(f"{strategy.code} belongs to {strategy.horizon}"),
            )

        key = (dataset.symbol, strategy.code)
        if key in seen:
            raise ConflictError(
                code="duplicate_plan_leg",
                message=f"duplicate plan leg {key}",
            )
        seen.add(key)

        exchange_instrument = await session.get(
            ExchangeInstrument,
            dataset.instrument_id,
        )
        if exchange_instrument is None:
            raise NotFoundError("exchange instrument")
        instrument = await paper_service.ensure_instrument(
            session,
            account,
            exchange_instrument,
        )
        session.add(
            PaperPlanLeg(
                plan_id=plan.id,
                dataset_id=dataset.id,
                instrument_id=instrument.id,
                symbol=dataset.symbol,
                strategy_code=strategy.code,
                strategy_version=strategy.version,
                params=input_leg.params,
                horizon=input_leg.horizon.value,
                spread_bps=input_leg.spread_bps,
            )
        )

    session.add(
        AuditLog(
            user_id=user.id,
            action="paper_plan.create",
            target_type="paper_plan",
            target_id=str(plan.id),
            outcome="created",
            detail={
                "name": plan.name,
                "leg_count": len(body.legs),
                "hypothesis": plan.hypothesis,
            },
        )
    )
    await session.commit()
    await session.refresh(plan)
    return PaperPlanView.model_validate(plan)


@router.get(
    "/plans",
    response_model=list[PaperPlanView],
)
async def plans(
    session: DatabaseSession,
    user: CurrentUser,
) -> list[PaperPlanView]:
    rows = list(
        (
            await session.execute(
                select(PaperPlan).where(PaperPlan.user_id == user.id).order_by(PaperPlan.created_at.desc())
            )
        ).scalars()
    )
    return [PaperPlanView.model_validate(row) for row in rows]


@router.post(
    "/plans/{plan_id}/status",
    response_model=PaperPlanView,
)
async def set_plan_status(
    plan_id: uuid.UUID,
    body: PlanStatusChange,
    session: DatabaseSession,
    user: ProtectedUser,
) -> PaperPlanView:
    plan = await session.get(
        PaperPlan,
        plan_id,
        with_for_update=True,
    )
    if plan is None or plan.user_id != user.id:
        raise NotFoundError("paper plan")

    transitions = {
        PlanStatus.DRAFT.value: {
            PlanStatus.RUNNING.value,
            PlanStatus.STOPPED.value,
        },
        PlanStatus.RUNNING.value: {
            PlanStatus.PAUSED.value,
            PlanStatus.STOPPED.value,
        },
        PlanStatus.PAUSED.value: {
            PlanStatus.RUNNING.value,
            PlanStatus.STOPPED.value,
        },
        PlanStatus.HALTED.value: {
            PlanStatus.PAUSED.value,
            PlanStatus.STOPPED.value,
        },
        PlanStatus.STOPPED.value: set(),
    }
    if body.status.value not in transitions.get(
        plan.status,
        set(),
    ):
        raise ConflictError(
            code="invalid_plan_transition",
            message=(f"cannot change plan from {plan.status} to {body.status.value}"),
        )

    previous = plan.status
    plan.status = body.status.value
    plan.halt_reason = body.reason if body.status == PlanStatus.STOPPED else None
    session.add(
        AuditLog(
            user_id=user.id,
            action="paper_plan.status",
            target_type="paper_plan",
            target_id=str(plan.id),
            outcome=plan.status,
            detail={
                "from": previous,
                "to": plan.status,
                "reason": body.reason,
            },
        )
    )
    await session.commit()
    await session.refresh(plan)
    return PaperPlanView.model_validate(plan)


@router.get("/plans/{plan_id}/cycles")
async def cycles(
    plan_id: uuid.UUID,
    session: DatabaseSession,
    user: CurrentUser,
) -> list[dict]:
    plan = await session.get(PaperPlan, plan_id)
    if plan is None or plan.user_id != user.id:
        raise NotFoundError("paper plan")
    rows = list(
        (
            await session.execute(
                select(PlanCycle)
                .where(PlanCycle.plan_id == plan.id)
                .order_by(PlanCycle.bar_ts.desc())
                .limit(200)
            )
        ).scalars()
    )
    return [
        {
            "id": str(row.id),
            "bar_ts": row.bar_ts,
            "status": row.status,
            "note": row.note,
            "summary": row.summary,
            "started_at": row.started_at,
            "finished_at": row.finished_at,
        }
        for row in rows
    ]
