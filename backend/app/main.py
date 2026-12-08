import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import (
    auth,
    demo,
    exchanges,
    feed,
    health,
    paper,
    portfolio,
    research,
)
from app.core.config import get_settings
from app.core.constants import (
    API_VERSION,
    APP_NAME,
    LIVE_TRADING_SUPPORTED,
)
from app.core.errors import DomainError

settings = get_settings()
logging.basicConfig(
    level=settings.log_level,
    format=("%(asctime)s %(levelname)s %(name)s %(message)s"),
)
log = logging.getLogger("cts.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if os.environ.get("CTS_ROLE", "api") != "api":
        raise RuntimeError("FastAPI process requires CTS_ROLE=api")
    if LIVE_TRADING_SUPPORTED:
        raise RuntimeError("this release must never support live trading")
    yield


app = FastAPI(
    title=APP_NAME,
    version=API_VERSION,
    lifespan=lifespan,
    docs_url="/docs" if settings.env != "production" else None,
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=[
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
        "OPTIONS",
    ],
    allow_headers=[
        "Content-Type",
        "X-CSRF-Token",
    ],
)


@app.exception_handler(DomainError)
async def domain_error_handler(
    request: Request,
    exc: DomainError,
) -> JSONResponse:
    log.warning(
        "domain error method=%s path=%s code=%s",
        request.method,
        request.url.path,
        exc.code,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=exc.as_dict(),
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    log.exception(
        "unhandled error method=%s path=%s",
        request.method,
        request.url.path,
    )
    return JSONResponse(
        status_code=500,
        content={
            "code": "internal_error",
            "message": "internal server error",
            "detail": {},
        },
    )


app.include_router(health.router, prefix="/api")
app.include_router(auth.router, prefix="/api")
app.include_router(exchanges.router, prefix="/api")
app.include_router(feed.router, prefix="/api")
app.include_router(research.router, prefix="/api")
app.include_router(portfolio.router, prefix="/api")
app.include_router(demo.router, prefix="/api")
app.include_router(paper.router, prefix="/api")
