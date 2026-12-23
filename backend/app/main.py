"""Application entrypoint."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.db import database_reachable, engine
from app.llm.client import build_provider
from app.observability import RequestIdMiddleware, configure_logging
from app.routers import auth, sessions

configure_logging(debug=settings.debug)
logger = logging.getLogger("cadence")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """One provider for the whole process: its HTTP client keeps connections open."""
    provider = build_provider()
    app.state.llm = provider
    logger.info(
        "started env=%s llm_provider=%s cost_ceiling=$%.2f",
        settings.environment,
        provider.name,
        settings.session_cost_ceiling_usd,
    )
    if not settings.llm_enabled:
        logger.warning(
            "ANTHROPIC_API_KEY is not set -- running the scripted interviewer. "
            "Everything works; the questions are fixed."
        )
    try:
        yield
    finally:
        close = getattr(provider, "aclose", None)
        if close is not None:
            await close()
        await engine.dispose()
        logger.info("shutdown complete")


app = FastAPI(
    title="Cadence API",
    description=(
        "Practice technical interviews with an interviewer that asks follow-up "
        "questions, then returns an evidence-based scorecard."
    ),
    version="1.0.0",
    lifespan=lifespan,
)

# The last one added is the outermost. CORS goes around the request id, so the
# 500 the inner one writes gets its CORS headers too and the page can read it.
app.add_middleware(RequestIdMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # Without this a page can't read the header, and someone who reports a bug
    # can't say which request it was.
    expose_headers=["X-Request-ID"],
)


@app.get("/health", tags=["ops"])
async def health() -> dict:
    """Liveness: this process can answer a request.

    It doesn't look at the database. A container that fails this is restarted,
    and restarting every replica because the database is slow only makes the
    recovery slower.
    """
    return {"status": "ok", "version": app.version}


@app.get("/ready", tags=["ops"])
async def ready() -> JSONResponse:
    """Readiness: send traffic here, or not. 503 while the database is away."""
    db_ok = await database_reachable()
    if not db_ok:
        logger.warning("readiness: database unreachable")

    provider = getattr(app.state, "llm", None)
    body = {
        "status": "ready" if db_ok else "not ready",
        "database": "up" if db_ok else "down",
        "llm_provider": provider.name if provider is not None else "unknown",
        "version": app.version,
    }
    return JSONResponse(
        status_code=status.HTTP_200_OK if db_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
        content=body,
    )


app.include_router(auth.router)
app.include_router(sessions.router)
