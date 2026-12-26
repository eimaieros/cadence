"""Settings, from the environment. A bad one stops the app from starting."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # The one next to docker-compose.yml, or one for the backend alone.
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Core -------------------------------------------------------------
    environment: Literal["local", "test", "production"] = "local"
    debug: bool = False

    # --- Database ---------------------------------------------------------
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/cadence"
    db_pool_size: int = Field(default=10, ge=1, le=100)
    db_max_overflow: int = Field(default=5, ge=0, le=100)
    db_echo: bool = False

    # --- Auth -------------------------------------------------------------
    # Production refuses to start with this one.
    jwt_secret: str = "dev-only-secret-change-me"
    jwt_algorithm: Literal["HS256"] = "HS256"
    access_token_ttl_minutes: int = Field(default=30, ge=1, le=24 * 60)
    refresh_token_ttl_days: int = Field(default=14, ge=1, le=365)

    # --- LLM --------------------------------------------------------------
    # Without a key the interviewer is the scripted one.
    anthropic_api_key: str | None = None
    llm_model_interviewer: str = "claude-sonnet-5-5"
    llm_model_scorer: str = "claude-haiku-4-5-20251001"
    # How much it thinks before a question. Somebody is waiting for it, so not
    # much. Empty for a model without the setting: Haiku 4.5 refuses it.
    llm_effort: Literal["low", "medium", "high"] | None = "low"
    # What it thinks counts as well.
    llm_max_tokens: int = Field(default=4096, ge=1, le=65_536)

    # What a session may spend before it gets no more questions. The one being
    # written can still cross it, and the scorecard comes after.
    session_cost_ceiling_usd: float = Field(default=0.50, gt=0, allow_inf_nan=False)

    # --- Edge -------------------------------------------------------------
    # Where the edge writes the viewer's "address:port", for the rate limits:
    # `CloudFront-Viewer-Address`. Only set it where nobody can get around that
    # edge, or anyone can write what they like in it.
    client_ip_header: str | None = None

    # --- CORS -------------------------------------------------------------
    # NoDecode, or pydantic-settings wants JSON here. It is a list with commas.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000"]
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @field_validator("llm_effort", mode="before")
    @classmethod
    def _empty_is_none(cls, v: object) -> object:
        return v or None

    @field_validator("client_ip_header")
    @classmethod
    def _header_name(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        name = v.strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
            raise ValueError(f"client_ip_header is not a header name: {v!r}")
        return name

    @field_validator("cors_origins")
    @classmethod
    def _no_wildcard_in_prod(cls, v: list[str], info) -> list[str]:
        # With allow_credentials, any site could act for whoever is signed in.
        env = (info.data or {}).get("environment")
        if env == "production" and "*" in v:
            raise ValueError("cors_origins cannot be '*' in production")
        return v

    @field_validator("jwt_secret")
    @classmethod
    def _reject_default_secret_in_prod(cls, v: str, info) -> str:
        env = (info.data or {}).get("environment")
        if env == "production" and len(v.encode("utf-8")) < 32:
            raise ValueError("jwt_secret must contain at least 32 UTF-8 bytes in production")
        return v

    @property
    def llm_enabled(self) -> bool:
        return bool(self.anthropic_api_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
