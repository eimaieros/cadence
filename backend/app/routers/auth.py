"""Sign up, sign in, and refresh tokens that work once.

Hashing a password takes bcrypt about a quarter of a second of CPU. On the event
loop that would stop every open interview for as long, so it runs in a thread;
bcrypt releases the GIL while it works.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.deps import CurrentUser, DbSession
from app.models import RefreshToken, User
from app.ratelimit import login_limit, register_limit
from app.schemas import RefreshRequest, TokenPair, UserCreate, UserLogin, UserOut
from app.security import (
    TokenError,
    create_access_token,
    decode_token_claims,
    hash_password,
    issue_refresh_token,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["auth"])

# Compared against when there is no such account, so that takes as long.
DUMMY_PASSWORD_HASH = hash_password("not-a-real-password")


async def _tokens_for(user: User, db: DbSession, family_id: uuid.UUID | None = None) -> TokenPair:
    # Expired rows can't be used, replayed or revoked any more. Nobody else
    # deletes them.
    await db.execute(
        delete(RefreshToken).where(
            RefreshToken.user_id == user.id, RefreshToken.expires_at < datetime.now(UTC)
        )
    )
    issued = issue_refresh_token(user.id)
    db.add(
        RefreshToken(
            token_id=issued.jti,
            user_id=user.id,
            family_id=family_id or uuid.uuid4(),
            expires_at=issued.expires_at,
        )
    )
    return TokenPair(
        access_token=create_access_token(user.id),
        refresh_token=issued.value,
        expires_in=settings.access_token_ttl_minutes * 60,
    )


@router.post(
    "/register",
    response_model=TokenPair,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(register_limit)],
)
async def register(payload: UserCreate, db: DbSession) -> TokenPair:
    user = User(
        email=payload.email.lower(),
        password_hash=await asyncio.to_thread(hash_password, payload.password),
        display_name=payload.display_name,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        # This does tell whoever asks that the address has an account. Hiding it
        # takes an email to confirm the address, and cadence sends none. The
        # limit on registrations is what makes trying a list of them slow.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Could not create that account",
        ) from None
    return await _tokens_for(user, db)


@router.post("/login", response_model=TokenPair, dependencies=[Depends(login_limit)])
async def login(payload: UserLogin, db: DbSession) -> TokenPair:
    result = await db.execute(select(User).where(User.email == payload.email.lower()))
    user = result.scalar_one_or_none()

    if user is None:
        await asyncio.to_thread(verify_password, payload.password, DUMMY_PASSWORD_HASH)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect email or password"
        )

    if not await asyncio.to_thread(verify_password, payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect email or password"
        )
    return await _tokens_for(user, db)


@router.post("/refresh", response_model=TokenPair)
async def refresh(payload: RefreshRequest, db: DbSession) -> TokenPair:
    try:
        claims = decode_token_claims(payload.refresh_token, expected_type="refresh")
    except TokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token"
        ) from None

    result = await db.execute(
        select(RefreshToken)
        .where(
            RefreshToken.token_id == claims.jti,
            RefreshToken.user_id == claims.subject,
        )
        .with_for_update()
    )
    current = result.scalar_one_or_none()
    if current is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token"
        )

    now = datetime.now(UTC)
    if current.used_at is not None or current.revoked_at is not None:
        # Used twice: one of the two has it by theft, and there is no telling
        # which. The commit comes first, because raising rolls back.
        await db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.family_id == current.family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=now)
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token"
        )

    user = await db.get(User, claims.subject)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token"
        )
    current.used_at = now
    return await _tokens_for(user, db, current.family_id)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(payload: RefreshRequest, db: DbSession) -> None:
    """Revoke the family. Says the same whether there was one or not."""
    try:
        claims = decode_token_claims(payload.refresh_token, expected_type="refresh")
    except TokenError:
        return

    result = await db.execute(
        select(RefreshToken)
        .where(
            RefreshToken.token_id == claims.jti,
            RefreshToken.user_id == claims.subject,
        )
        .with_for_update()
    )
    current = result.scalar_one_or_none()
    if current is not None:
        await db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.family_id == current.family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=datetime.now(UTC))
        )


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> User:
    return user  # response_model leaves the password hash out
