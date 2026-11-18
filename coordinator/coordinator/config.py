"""Настройки координатора из переменных окружения. Секреты в коде не хранятся."""

from functools import lru_cache
from pathlib import Path
from typing import Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from shared.config import HARD_MAX_RPS

from coordinator.credentials import validate_key


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: SecretStr
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    agent_enrollment_key: SecretStr | None = None
    heartbeat_interval_s: float = Field(default=5.0, gt=0)
    lease_seconds: int = Field(default=30, gt=0)
    chunk_max_attempts: int = Field(default=3, ge=1)
    idempotency_ttl_s: int = Field(default=600, gt=0)
    min_free_space_mb: int = Field(default=1024, ge=0)
    lease_idle_wait_s: float = Field(default=5.0, gt=0)
    total_rps: float = Field(default=30.0, gt=0, le=HARD_MAX_RPS)
    token_rotation_grace_s: float = Field(default=12.0, gt=0)
    jwt_secret: SecretStr | None = None
    jwt_ttl_s: int = Field(default=1800, gt=0)
    jwt_max_session_s: int = Field(default=28800, gt=0)
    cookie_secure: bool = True
    login_max_failures: int = Field(default=5, ge=1)
    login_lockout_s: int = Field(default=300, gt=0)
    credentials_key: SecretStr | None = None
    agent_coordinator_url: str = "https://proxy:8443"
    agent_ca_file: Path | None = Path("/certs/agent-ca.crt")
    agent_dist_dir: Path = Path("/app/agent-dist")
    deploy_register_timeout_s: float = Field(default=90.0, gt=0)
    log_level: str = "INFO"
    configure_logs: bool = True
    worker_state_ttl_s: int = Field(default=15, gt=0)
    reaper_enabled: bool = True
    reaper_interval_s: float = Field(default=5.0, gt=0)
    worker_offline_after_missed: int = Field(default=2, ge=1)
    download_stale_s: float = Field(default=60.0, gt=0)
    download_max_attempts: int = Field(default=3, ge=1)
    orphan_found_after_s: float = Field(default=300.0, gt=0)
    reaper_startup_grace_s: float = Field(default=15.0, ge=0)

    producer_enabled: bool = True
    producer_interval_s: float = Field(default=5.0, gt=0)
    producer_reserve_per_agent: int = Field(default=2, ge=1)

    lifecycle_enabled: bool = True
    lifecycle_interval_s: float = Field(default=2.0, gt=0)

    aggregator_enabled: bool = True
    aggregator_interval_s: float = Field(default=2.0, gt=0)

    metrics_enabled: bool = True
    metrics_interval_s: float = Field(default=30.0, gt=0)
    metrics_retention_days: int = Field(default=7, ge=1)

    @field_validator("credentials_key", mode="before")
    @classmethod
    def _empty_key_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def min_free_bytes(self) -> int:
        return self.min_free_space_mb * 1024 * 1024

    @property
    def worker_offline_after_s(self) -> float:
        return self.heartbeat_interval_s * self.worker_offline_after_missed

    @model_validator(mode="after")
    def _check_urls(self) -> Self:
        if not self.database_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must start with postgresql+asyncpg://")
        if not self.redis_url.get_secret_value().startswith(("redis://", "rediss://")):
            raise ValueError("REDIS_URL must start with redis:// or rediss://")
        if self.jwt_secret is not None:
            secret = self.jwt_secret.get_secret_value()
            if len(secret) < 32:
                raise ValueError("JWT_SECRET must be at least 32 characters")
            if secret.startswith("change-me"):
                raise ValueError("JWT_SECRET is still the placeholder from .env.example")
        if self.credentials_key is not None:
            validate_key(self.credentials_key.get_secret_value())
        if self.jwt_max_session_s < self.jwt_ttl_s:
            raise ValueError("JWT_MAX_SESSION_S must not be less than JWT_TTL_S")
        if (
            self.agent_enrollment_key is not None
            and not self.agent_enrollment_key.get_secret_value()
        ):
            raise ValueError(
                "AGENT_ENROLLMENT_KEY must not be empty (unset it to disable register)"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # database_url приходит из env
