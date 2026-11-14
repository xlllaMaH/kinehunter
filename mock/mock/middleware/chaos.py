"""Сбои мока для проверки агента: 429 с `Retry-After` (5.04), 5xx (5.05); остальные в 5.06–5.09."""

import random
import time
from dataclasses import dataclass, field
from email.utils import formatdate
from enum import StrEnum
from http import HTTPStatus
from threading import Lock
from typing import Annotated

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
    server_error_probability: float = Field(default=0.0, ge=0, le=1)
    server_error_statuses: list[Annotated[int, Field(ge=500, le=599)]] = Field(
        default_factory=lambda: [500, 502, 503], min_length=1
    )


@dataclass(frozen=True)
class Fault:
    """Сбой, которым мок отвечает вместо обычного ответа."""

    status: int
    body: str
    headers: dict[str, str] = field(default_factory=dict)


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

    def roll(self) -> Fault | None:
        """Сбой для этого запроса или None, если пропускаем. Сначала 429, потом 5xx."""
        with self._lock:
            config = self._config
            if config.rate_limit_probability > 0 and (
                self._rng.random() < config.rate_limit_probability
            ):
                return Fault(429, "Too Many Requests", retry_after_header(config))
            if config.server_error_probability > 0 and (
                self._rng.random() < config.server_error_probability
            ):
                status = self._rng.choice(config.server_error_statuses)
                return Fault(status, HTTPStatus(status).phrase)
            return None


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
    """ASGI-middleware: часть запросов к сайту получает сбой до того, как дойдёт до ручек."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(_EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return
        fault = CHAOS.roll()
        if fault is None:
            await self.app(scope, receive, send)
            return
        response = PlainTextResponse(fault.body, status_code=fault.status, headers=fault.headers)
        await response(scope, receive, send)
