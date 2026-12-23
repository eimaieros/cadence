"""Shared dependencies: who is asking, and is this session theirs.

Every route that touches a session gets it from `get_owned_session`, so the
ownership check is in one place and no handler can forget it.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, HTTPException, Path, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.models import InterviewSession, User
from app.security import TokenError, decode_token

bearer = HTTPBearer(auto_error=False)

CREDENTIALS_ERROR = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Not authenticated",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_current_user(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    if creds is None or not creds.credentials:
        raise CREDENTIALS_ERROR
    try:
        user_id = decode_token(creds.credentials, expected_type="access")
    except TokenError:
        raise CREDENTIALS_ERROR from None

    user = await db.get(User, user_id)
    if user is None:
        # A good token for an account that was deleted.
        raise CREDENTIALS_ERROR
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]
DbSession = Annotated[AsyncSession, Depends(get_db)]


async def get_owned_session(
    session_id: Annotated[uuid.UUID, Path()],
    user: CurrentUser,
    db: DbSession,
) -> InterviewSession:
    """The caller's session, without its turns and scorecard.

    Someone else's is a 404, not a 403: a 403 would say that the id exists.
    """
    stmt = select(InterviewSession).where(
        InterviewSession.id == session_id,
        InterviewSession.user_id == user.id,
    )
    result = await db.execute(stmt)
    found = result.scalar_one_or_none()
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
    return found


OwnedSession = Annotated[InterviewSession, Depends(get_owned_session)]
