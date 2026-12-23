"""Fixtures. The tests run on PostgreSQL: the schema has JSONB, enums and pgvector.

The tables are dropped and created for every test. Rolling back one transaction
would be faster, but the stream saves its turn in a transaction of its own.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault(
    "DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/cadence_test"
)
os.environ.setdefault("JWT_SECRET", "test-secret")

from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.db import Base, get_db  # noqa: E402
from app.llm.client import ScriptedProvider  # noqa: E402
from app.main import app as fastapi_app  # noqa: E402

TEST_DB_URL = os.environ["DATABASE_URL"]


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture(autouse=True)
async def reset_rate_limiters():
    """They are shared by the whole process: the sixth test to register somebody
    would get a 429 because of the other five."""
    from app import ratelimit

    limiters = [
        ratelimit.login_limit,
        ratelimit.register_limit,
        ratelimit.session_create_limit,
        ratelimit.stream_limit,
    ]
    for limiter in limiters:
        limiter.limiter.reset()
    yield
    for limiter in limiters:
        limiter.limiter.reset()


@pytest_asyncio.fixture
async def engine():
    eng = create_async_engine(TEST_DB_URL, poolclass=None)
    async with eng.begin() as conn:
        # The migration does this in production; create_all does not know to.
        await conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(engine):
    return async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


@pytest_asyncio.fixture
async def app(engine, session_factory, monkeypatch):
    """The app, with the test database and the scripted interviewer."""
    import app.db as db_module
    import app.routers.sessions as sessions_module

    monkeypatch.setattr(db_module, "SessionFactory", session_factory)
    monkeypatch.setattr(sessions_module, "SessionFactory", session_factory, raising=False)

    async def _override_db() -> AsyncGenerator:
        async with session_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    fastapi_app.dependency_overrides[get_db] = _override_db
    # Zero delay: the streaming behaviour is what is under test, not the pacing.
    fastapi_app.state.llm = ScriptedProvider(delay=0.0)
    yield fastapi_app
    fastapi_app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client(app) -> AsyncGenerator[AsyncClient, None]:
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c


async def _register(client: AsyncClient, email: str, name: str) -> str:
    resp = await client.post(
        "/auth/register",
        json={"email": email, "password": "correct-horse-battery", "display_name": name},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


@pytest_asyncio.fixture
async def auth_client(client: AsyncClient) -> AsyncClient:
    token = await _register(client, "rodrigo@example.com", "Rodrigo")
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest_asyncio.fixture
async def other_client(app) -> AsyncGenerator[AsyncClient, None]:
    """A second, unrelated account -- used to prove cross-user isolation."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        token = await _register(c, "someone.else@example.com", "Someone Else")
        c.headers["Authorization"] = f"Bearer {token}"
        yield c
