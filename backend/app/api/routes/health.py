from fastapi import APIRouter
from sqlalchemy import text

from app.api.deps import DatabaseSession
from app.core.constants import (
    API_VERSION,
    IMPLEMENTED_ENVIRONMENTS,
    LIVE_TRADING_SUPPORTED,
)

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live")
async def live() -> dict:
    return {
        "status": "ok",
        "version": API_VERSION,
        "live_trading_supported": LIVE_TRADING_SUPPORTED,
    }


@router.get("/ready")
async def ready(session: DatabaseSession) -> dict:
    await session.execute(text("SELECT 1"))
    return {
        "status": "ready",
        "implemented_environments": sorted(item.value for item in IMPLEMENTED_ENVIRONMENTS),
    }
