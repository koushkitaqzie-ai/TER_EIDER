from fastapi import APIRouter
from sqlalchemy import select

from app.api.deps import (
    CurrentUser,
    DatabaseSession,
    ProtectedUser,
)
from app.core.errors import ConflictError
from app.models.portfolio import PortfolioPolicy
from app.schemas.base import (
    PortfolioPolicyCreate,
    PortfolioPolicyView,
)
from app.services.portfolio_service import (
    validate_horizon_shares,
)

router = APIRouter(prefix="/portfolio", tags=["portfolio"])


@router.post(
    "/policies",
    response_model=PortfolioPolicyView,
    status_code=201,
)
async def create_policy(
    body: PortfolioPolicyCreate,
    session: DatabaseSession,
    user: ProtectedUser,
) -> PortfolioPolicyView:
    existing = (
        await session.execute(
            select(PortfolioPolicy).where(
                PortfolioPolicy.user_id == user.id,
                PortfolioPolicy.name == body.name,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(
            code="policy_name_exists",
            message="policy name already exists",
        )

    row = PortfolioPolicy(
        user_id=user.id,
        **body.model_dump(),
    )
    validate_horizon_shares(row)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return PortfolioPolicyView.model_validate(row)


@router.get(
    "/policies",
    response_model=list[PortfolioPolicyView],
)
async def policies(
    session: DatabaseSession,
    user: CurrentUser,
) -> list[PortfolioPolicyView]:
    rows = list(
        (
            await session.execute(
                select(PortfolioPolicy)
                .where(PortfolioPolicy.user_id == user.id)
                .order_by(PortfolioPolicy.name)
            )
        ).scalars()
    )
    return [PortfolioPolicyView.model_validate(row) for row in rows]
