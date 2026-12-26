"""FastAPI dependencies: DB session, clock, and per-user bearer auth."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import Cookie, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.domain.errors import AuthError
from app.services.auth import AuthenticatedUser, authenticate_token

SESSION_COOKIE_NAME = "twiggy_session"


def get_now() -> datetime:
    return datetime.now(timezone.utc)


def extract_bearer(authorization: str | None) -> str:
    if not authorization:
        raise AuthError("Missing Authorization header.")
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthError("Authorization header must be 'Bearer <token>'.")
    return parts[1].strip()


async def get_current_user(
    authorization: str | None = Header(default=None),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    session: AsyncSession = Depends(get_session),
    now: datetime = Depends(get_now),
) -> AuthenticatedUser:
    if authorization:
        raw = extract_bearer(authorization)
    elif session_cookie:
        raw = session_cookie.strip()
    else:
        raise AuthError("Missing Authorization header.")
    return await authenticate_token(session, raw, now=now)
