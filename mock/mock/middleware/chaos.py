"""Сбои мока для проверки агента: 429 с `Retry-After` (5.04), 5xx (5.05), задержки (5.06)."""

import asyncio
import random
import time
from dataclasses import dataclass, field
from email.utils import formatdate
from enum import StrEnum
from http import HTTPStatus
from threading import Lock
from typing import Annotated, Self

from pydantic import BaseModel, Field, model_validator
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Служебные пути сбоям не подвержены: иначе нельзя ни управлять моком, ни проверить его здоровье
_EXEMPT_PREFIXES = ("/_admin", "/_health")
_DEFAULT_SEED = 42
# Медленное тело уходит кусками по 1/20 секунды отдачи: на скорости 20 КБ/с это куски по 1 КБ
_SLOW_BODY_TICKS_PER_S = 20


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
    # Задержка перед ответом (любым, в том числе сбоем): от delay_min_ms до delay_max_ms
    delay_probability: float = Field(default=0.0, ge=0, le=1)
    delay_min_ms: int = Field(default=500, ge=0, le=60_000)
    delay_max_ms: int = Field(default=2000, ge=0, le=60_000)
    # Медленная отдача тела успешного ответа: байт в секунду
    slow_body_probability: float = Field(default=0.0, ge=0, le=1)
    slow_body_bytes_per_s: int = Field(default=32 * 1024, ge=1)

    @model_validator(mode="after")
    def _check_delay_range(self) -> Self:
        if self.delay_min_ms > self.delay_max_ms:
            raise ValueError("delay_min_ms must not exceed delay_max_ms")
        return self


@dataclass(frozen=True)
class Fault:
    """Сбой, которым мок отвечает вместо обычного ответа."""

    status: int
    body: str
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Plan:
    """Что мок сделает с этим запросом: подождёт, ответит сбоем или отдаст тело медленно."""

    delay_s: float = 0.0
    fault: Fault | None = None
    body_bytes_per_s: int | None = None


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

    def _hit(self, probability: float) -> bool:
        # при нулевой вероятности генератор не трогаем: включённый один сбой не сдвигает другие
        return probability > 0 and self._rng.random() < probability

    def roll(self) -> Plan:
        """План запроса: задержка, затем 429, затем 5xx; медленное тело только без сбоя."""
        with self._lock:
            config = self._config
            delay_s = 0.0
            if self._hit(config.delay_probability):
                delay_s = self._rng.randint(config.delay_min_ms, config.delay_max_ms) / 1000
            if self._hit(config.rate_limit_probability):
                fault = Fault(429, "Too Many Requests", retry_after_header(config))
                return Plan(delay_s, fault)
            if self._hit(config.server_error_probability):
                status = self._rng.choice(config.server_error_statuses)
                return Plan(delay_s, Fault(status, HTTPStatus(status).phrase))
            slow = self._hit(config.slow_body_probability)
            return Plan(delay_s, None, config.slow_body_bytes_per_s if slow else None)


CHAOS = Chaos()


def retry_after_header(config: ChaosConfig, now: float | None = None) -> dict[str, str]:
    """Заголовок `Retry-After` в нужном формате или пустой словарь."""
    if config.retry_after_format is RetryAfterFormat.SECONDS:
        return {"Retry-After": str(config.retry_after_seconds)}
    if config.retry_after_format is RetryAfterFormat.HTTP_DATE:
        moment = (time.time() if now is None else now) + config.retry_after_seconds
        return {"Retry-After": formatdate(moment, usegmt=True)}
    return {}


def throttled(send: Send, bytes_per_s: int) -> Send:
    """`send`, который отдаёт тело кусками с паузами, чтобы выходила заданная скорость."""
    step = max(1, bytes_per_s // _SLOW_BODY_TICKS_PER_S)

    async def slow_send(message: Message) -> None:
        body = message.get("body", b"")
        if message["type"] != "http.response.body" or len(body) <= step:
            await send(message)
            return
        more = message.get("more_body", False)
        for start in range(0, len(body), step):
            piece = body[start : start + step]
            last = start + step >= len(body)
            await send({"type": message["type"], "body": piece, "more_body": more or not last})
            if more or not last:
                await asyncio.sleep(len(piece) / bytes_per_s)

    return slow_send


class ChaosMiddleware:
    """ASGI-middleware: запросы к сайту задерживаются, получают сбой или медленное тело."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(_EXEMPT_PREFIXES):
            await self.app(scope, receive, send)
            return
        plan = CHAOS.roll()
        if plan.delay_s:
            await asyncio.sleep(plan.delay_s)
        if plan.fault is not None:
            response = PlainTextResponse(
                plan.fault.body, status_code=plan.fault.status, headers=plan.fault.headers
            )
            await response(scope, receive, send)
            return
        if plan.body_bytes_per_s is not None:
            send = throttled(send, plan.body_bytes_per_s)
        await self.app(scope, receive, send)
