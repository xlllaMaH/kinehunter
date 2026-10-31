"""Настройки координатора из переменных окружения. Секреты в коде не хранятся."""

from functools import lru_cache
from typing import Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from shared.config import HARD_MAX_RPS


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: SecretStr
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    agent_enrollment_key: SecretStr | None = None
    heartbeat_interval_s: float = Field(default=5.0, gt=0)
    lease_seconds: int = Field(default=30, gt=0)
    chunk_max_attempts: int = Field(default=3, ge=1)
    idempotency_ttl_s: int = Field(default=600, gt=0)
    lease_idle_wait_s: float = Field(default=5.0, gt=0)
    total_rps: float = Field(default=30.0, gt=0, le=HARD_MAX_RPS)
    worker_state_ttl_s: int = Field(default=15, gt=0)

    @model_validator(mode="after")
    def _check_urls(self) -> Self:
        if not self.database_url.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must start with postgresql+asyncpg://")
        if not self.redis_url.get_secret_value().startswith(("redis://", "rediss://")):
            raise ValueError("REDIS_URL must start with redis:// or rediss://")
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
