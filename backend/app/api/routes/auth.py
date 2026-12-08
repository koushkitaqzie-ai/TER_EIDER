from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Response
from sqlalchemy import select

from app.api.deps import (
    CurrentUser,
    DatabaseSession,
    ProtectedUser,
)
from app.core.config import get_settings
from app.core.constants import (
    SESSION_COOKIE,
)
from app.core.errors import AuthError
from app.core.security import (
    new_token,
    token_fingerprint,
    verify_password,
)
from app.models.account import Session, User
from app.schemas.base import (
    LoginRequest,
    LoginResponse,
    Message,
    UserView,
)

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=LoginResponse)
async def login(
    body: LoginRequest,
    response: Response,
    session: DatabaseSession,
) -> LoginResponse:
    settings = get_settings()
    email = body.email.strip().lower()
    user = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if (
        user is None
        or not user.is_active
        or not verify_password(
            body.password,
            user.password_hash,
        )
    ):
        raise AuthError("email or password is incorrect")

    raw_token = new_token()
    csrf = new_token()
    expires_at = datetime.now(UTC) + timedelta(hours=settings.session_ttl_hours)
    session.add(
        Session(
            user_id=user.id,
            token_fingerprint=token_fingerprint(raw_token),
            csrf_token=csrf,
            expires_at=expires_at,
        )
    )
    await session.commit()

    response.set_cookie(
        SESSION_COOKIE,
        raw_token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
        max_age=settings.session_ttl_hours * 3600,
        path="/",
    )
    response.set_cookie(
        "cts_csrf",
        csrf,
        httponly=False,
        secure=settings.cookie_secure,
        samesite="strict",
        max_age=settings.session_ttl_hours * 3600,
        path="/",
    )
    return LoginResponse(
        user=UserView.model_validate(user),
        csrf_token=csrf,
        expires_at=expires_at,
    )


@router.post("/logout", response_model=Message)
async def logout(
    response: Response,
    session: DatabaseSession,
    user: ProtectedUser,
) -> Message:
    rows = list(
        (
            await session.execute(
                select(Session).where(
                    Session.user_id == user.id,
                    Session.revoked_at.is_(None),
                )
            )
        ).scalars()
    )
    now = datetime.now(UTC)
    for row in rows:
        row.revoked_at = now
    await session.commit()

    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie("cts_csrf", path="/")
    return Message(message="logged out")


@router.get("/me", response_model=UserView)
async def me(user: CurrentUser) -> UserView:
    return UserView.model_validate(user)
