from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEV_SECRET_KEY = "dev-only-clearflow-secret-change-me-0123456789abcdef0123456789abcdef"


class Settings(BaseSettings):
    """Strongly typed runtime configuration loaded from environment and ``.env``."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "ClearFlow"
    environment: Literal["local", "test", "production"] = "local"
    api_v1_prefix: str = "/api/v1"

    database_url: str = "postgresql+psycopg://clearflow:clearflow@localhost:5432/clearflow"

    redis_enabled: bool = True
    redis_url: str = "redis://localhost:6379/0"
    redis_socket_timeout_seconds: float = Field(default=0.25, gt=0, le=5)
    idempotency_cache_enabled: bool = True
    idempotency_cache_ttl_seconds: int = Field(default=86_400, ge=60)
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = Field(default=60, ge=1)
    rate_limit_transfer_requests: int = Field(default=600, ge=1)
    rate_limit_login_requests: int = Field(default=60, ge=1)

    secret_key: str = Field(default=DEV_SECRET_KEY, min_length=32)
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    access_token_expire_minutes: int = Field(default=60, ge=1, le=1440)
    bcrypt_rounds: int = Field(default=12, ge=4, le=16)

    aml_high_value_threshold_eur: Decimal = Field(default=Decimal("10000"), gt=0)
    aml_structuring_lower_eur: Decimal = Field(default=Decimal("7000"), gt=0)
    aml_structuring_upper_eur: Decimal = Field(default=Decimal("9999"), gt=0)
    aml_structuring_cumulative_threshold_eur: Decimal = Field(default=Decimal("10000"), gt=0)
    aml_structuring_window_hours: int = Field(default=24, ge=1, le=720)
    aml_structuring_min_transactions: int = Field(default=3, ge=2, le=100)
    aml_sanctions_fuzzy_threshold: float = Field(default=0.86, ge=0.0, le=1.0)
    aml_sanctions_list_path: str = "samples/sanctions_list.json"

    llm_provider: Literal["mock", "openai_compatible"] = "mock"
    llm_api_key: str | None = None
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    llm_mock_model: str = "clearflow-mock-deterministic-v1"

    outbox_dispatch_enabled: bool = False
    outbox_poll_interval_seconds: float = Field(default=5.0, gt=0, le=3600)
    outbox_batch_size: int = Field(default=100, ge=1, le=1000)
    outbox_stream_name: str = "clearflow:outbox"

    max_statement_bytes: int = Field(default=2_097_152, ge=1024, le=50_000_000)
    demo_password: str = "ClearFlow-Demo-2026!"

    @model_validator(mode="after")
    def validate_consistency(self) -> Self:
        if self.aml_structuring_upper_eur < self.aml_structuring_lower_eur:
            raise ValueError("AML_STRUCTURING_UPPER_EUR must be >= AML_STRUCTURING_LOWER_EUR")
        if self.environment == "production" and self.secret_key == DEV_SECRET_KEY:
            raise ValueError("SECRET_KEY must be changed from the development default in production")
        if self.environment == "production" and self.llm_provider == "openai_compatible" and not self.llm_api_key:
            raise ValueError("LLM_API_KEY is required for openai_compatible mode in production")
        return self

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    def resolve_path(self, value: str | Path) -> Path:
        """Resolve a relative project path against the repository root."""

        path = Path(value)
        if path.is_absolute():
            return path
        candidate = Path.cwd() / path
        if candidate.exists():
            return candidate
        return PROJECT_ROOT / path


@lru_cache
def get_settings() -> Settings:
    return Settings()
