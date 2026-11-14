"""Сбои мока для проверки агента: 429 с `Retry-After` (5.04); остальные добавятся в 5.05–5.09."""

import random
import time
from email.utils import formatdate
from enum import StrEnum
from threading import Lock

from pydantic import BaseModel, Field
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

# Служебные пути сбоям не подвержены: иначе нельзя ни управлять моком, ни проверить его здоровье
_EXEMPT_PREFIXES = ("/_admin", "/_health")
_DEFAULT_SEED = 42


class RetryAfterFormat(StrEnum):
    """Как мок сообщает паузу: число секунд, дата по RFC 9110 или никак."""

    SECONDS = "seconds"
    HTTP_DATE = "http_date"
    NONE = "none"


class ChaosConfig(BaseModel):
    rate_limit_probability: float = Field(default=0.0, ge=0, le=1)
    retry_after_format: RetryAfterFormat = RetryAfterFormat.SECONDS
    retry_after_seconds: int = Field(default=2, ge=1, le=3600)


class Chaos:
    """Настройки сбоев и их генератор случайных чисел (с зерном: тесты повторяются)."""

    def __init__(self, seed: int = _DEFAULT_SEED) -> None:
        self._lock = Lock()
        self._seed = seed
        self._rng = random.Random(seed)
        self._config = ChaosConfig()

    @property
    def config(self) -> ChaosConfig:
        with self._lock:
            return self._config.model_copy()

    def configure(self, config: ChaosConfig) -> None:
        with self._lock:
            self._config = config.model_copy()

    def reset(self) -> None:
        """Вернуть «всё спокойно» и начальное зерно."""
        with self._lock:
            self._config = ChaosConfig()
            self._rng = random.Random(self._seed)

    def roll_rate_limit(self) -> ChaosConfig | None:
        """Настройки, если этот запрос получает 429; None, если пропускаем."""
        with self._lock:
            probability = self._config.rate_limit_probability
            if probability <= 0 or self._rng.random() >= probability:
                return None
            return self._config.model_copy()


CHAOS = Chaos()


def retry_after_header(config: ChaosConfig, now: float | None = None) -> dict[str, str]:
    """Заголовок `Retry-After` в нужном формате или пустой словарь."""
    if config.retry_after_format is RetryAfterFormat.SECONDS:
        return {"Retry-After": str(config.retry_after_seconds)}
    if config.retry_after_format is RetryAfterFormat.HTTP_DATE:
        moment = (time.time() if now is None else now) + config.retry_after_seconds
        return {"Retry-After": formatdate(moment, usegmt=True)}
    return {}


class ChaosMiddleware:
    """ASGI-middleware: часть запросов к сайту получает 429 до того, как дойдёт до ручек."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(_EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return
        limited = CHAOS.roll_rate_limit()
        if limited is None:
            await self.app(scope, receive, send)
            return
        response = PlainTextResponse(
            "Too Many Requests", status_code=429, headers=retry_after_header(limited)
        )
        await response(scope, receive, send)
