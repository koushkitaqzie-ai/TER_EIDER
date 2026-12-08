import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Cookie, Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
)
from app.core.errors import (
    AuthError,
    ForbiddenError,
    NotFoundError,
)
from app.core.security import (
    constant_time_equals,
    token_fingerprint,
)
from app.db.session import get_session
from app.models.account import Session, User

DatabaseSession = Annotated[
    AsyncSession,
    Depends(get_session),
]


async def current_user(
    session: DatabaseSession,
    raw_token: Annotated[
        str | None,
        Cookie(alias=SESSION_COOKIE),
    ] = None,
) -> User:
    if not raw_token:
        raise AuthError()

    fingerprint = token_fingerprint(raw_token)
    row = (
        await session.execute(
            select(Session, User)
            .join(User, User.id == Session.user_id)
            .where(
                Session.token_fingerprint == fingerprint,
                Session.revoked_at.is_(None),
                Session.expires_at > datetime.now(UTC),
                User.is_active.is_(True),
            )
        )
    ).first()
    if row is None:
        raise AuthError()

    return row[1]


CurrentUser = Annotated[User, Depends(current_user)]


async def csrf_protected(
    request: Request,
    session: DatabaseSession,
    user: CurrentUser,
    raw_token: Annotated[
        str | None,
        Cookie(alias=SESSION_COOKIE),
    ] = None,
    csrf_cookie: Annotated[
        str | None,
        Cookie(alias=CSRF_COOKIE),
    ] = None,
    csrf_header: Annotated[
        str | None,
        Header(alias=CSRF_HEADER),
    ] = None,
) -> User:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return user
    if not raw_token or not csrf_cookie or not csrf_header:
        raise ForbiddenError("CSRF token is missing")

    stored = (
        await session.execute(
            select(Session).where(
                Session.token_fingerprint == token_fingerprint(raw_token),
                Session.user_id == user.id,
                Session.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if stored is None:
        raise AuthError()

    if not (
        constant_time_equals(csrf_cookie, csrf_header)
        and constant_time_equals(
            stored.csrf_token,
            csrf_header,
        )
    ):
        raise ForbiddenError("CSRF token is invalid")
    return user


ProtectedUser = Annotated[User, Depends(csrf_protected)]


def ensure_owner(user: User) -> None:
    if user.role != "owner":
        raise ForbiddenError("owner role required")


async def owned_row(
    session: AsyncSession,
    model,
    row_id: uuid.UUID,
    user: User,
    label: str,
):
    row = await session.get(model, row_id)
    if row is None or row.user_id != user.id:
        raise NotFoundError(label)
    return row
