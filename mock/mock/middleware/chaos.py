"""Сбои мока: 429, 5xx, задержки, обрывы, лимит RPS (5.04–5.08) и сценарии из них (5.09)."""

import asyncio
import math
import random
import time
from collections.abc import Callable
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
# В какой доле заявленной длины обрывается тело
_TRUNCATE_RANGE = (0.1, 0.9)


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
    # Обрыв посреди тела: уходит от 10% до 90% заявленной длины, потом соединение закрывается
    truncate_probability: float = Field(default=0.0, ge=0, le=1)
    # Сервер «не понял» Range: отвечает 200 и целым телом вместо 206
    ignore_range_probability: float = Field(default=0.0, ge=0, le=1)
    # Общий лимит мока: запросы сверх rps_limit в секунду получают 429 (0 выключает).
    # rps_burst: сколько запросов подряд проходит из запаса; по умолчанию столько же, сколько rps
    rps_limit: float = Field(default=0.0, ge=0, le=100_000)
    rps_burst: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _check_delay_range(self) -> Self:
        if self.delay_min_ms > self.delay_max_ms:
            raise ValueError("delay_min_ms must not exceed delay_max_ms")
        return self


class TokenBucket:
    """Ведро токенов: `rate` токенов в секунду, вмещает `burst`; запрос забирает один токен."""

    def __init__(
        self, rate: float, burst: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._rate = rate
        self._burst = burst
        self._clock = clock
        self._tokens = float(burst)
        self._last = clock()

    def take(self) -> bool:
        now = self._clock()
        self._tokens = min(self._burst, self._tokens + (now - self._last) * self._rate)
        self._last = now
        if self._tokens < 1:
            return False
        self._tokens -= 1
        return True


def make_bucket(config: ChaosConfig, clock: Callable[[], float]) -> TokenBucket | None:
    if config.rps_limit <= 0:
        return None
    burst = config.rps_burst or max(1, math.ceil(config.rps_limit))
    return TokenBucket(config.rps_limit, burst, clock)


class Scenario(StrEnum):
    """Готовые наборы сбоев для `PUT /_admin/scenario`; CUSTOM: настройки заданы вручную."""

    NORMAL = "normal"
    RATE_LIMIT_STORM = "rate_limit_storm"
    FLAKY_5XX = "flaky_5xx"
    SLOW_NETWORK = "slow_network"
    CUSTOM = "custom"


SCENARIOS: dict[Scenario, ChaosConfig] = {
    Scenario.NORMAL: ChaosConfig(),
    # Шторм 429: большая часть запросов получает отказ с паузой в 2 с
    Scenario.RATE_LIMIT_STORM: ChaosConfig(rate_limit_probability=0.6, retry_after_seconds=2),
    # Нестабильный сервер: каждый третий запрос получает 500, 502 или 503
    Scenario.FLAKY_5XX: ChaosConfig(server_error_probability=0.3),
    # Плохая сеть: задержки до 1,5 с, медленные тела и редкие обрывы
    Scenario.SLOW_NETWORK: ChaosConfig(
        delay_probability=0.5,
        delay_min_ms=200,
        delay_max_ms=1500,
        slow_body_probability=0.5,
        slow_body_bytes_per_s=64 * 1024,
        truncate_probability=0.05,
    ),
}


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
    truncate_fraction: float | None = None
    ignore_range: bool = False


class Chaos:
    """Настройки сбоев и их генератор случайных чисел (с зерном: тесты повторяются)."""

    def __init__(
        self, seed: int = _DEFAULT_SEED, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._lock = Lock()
        self._seed = seed
        self._clock = clock
        self._rng = random.Random(seed)
        self._config = ChaosConfig()
        self._scenario = Scenario.NORMAL
        self._bucket: TokenBucket | None = None

    @property
    def config(self) -> ChaosConfig:
        with self._lock:
            return self._config.model_copy()

    @property
    def scenario(self) -> Scenario:
        with self._lock:
            return self._scenario

    def configure(self, config: ChaosConfig, scenario: Scenario = Scenario.CUSTOM) -> None:
        with self._lock:
            self._config = config.model_copy()
            self._scenario = scenario
            self._bucket = make_bucket(self._config, self._clock)  # новое ведро: сразу полное

    def apply(self, scenario: Scenario) -> None:
        """Включить готовый сценарий: он заменяет все текущие настройки сбоев."""
        self.configure(SCENARIOS[scenario], scenario)

    def reset(self) -> None:
        """Вернуть «всё спокойно» и начальное зерно."""
        with self._lock:
            self._config = ChaosConfig()
            self._scenario = Scenario.NORMAL
            self._bucket = None
            self._rng = random.Random(self._seed)

    def _hit(self, probability: float) -> bool:
        # при нулевой вероятности генератор не трогаем: включённый один сбой не сдвигает другие
        return probability > 0 and self._rng.random() < probability

    def roll(self) -> Plan:
        """План запроса: лимит мока, задержка, 429, 5xx; остальное только без этих сбоев."""
        with self._lock:
            config = self._config
            if self._bucket is not None and not self._bucket.take():
                return Plan(0.0, Fault(429, "Too Many Requests", retry_after_header(config)))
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
            cut = (
                self._rng.uniform(*_TRUNCATE_RANGE)
                if self._hit(config.truncate_probability)
                else None
            )
            ignore_range = self._hit(config.ignore_range_probability)
            return Plan(
                delay_s, None, config.slow_body_bytes_per_s if slow else None, cut, ignore_range
            )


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


def truncated(send: Send, fraction: float) -> Send:
    """`send`, который выпускает только `fraction` заявленной длины тела и не завершает ответ.

    Ответ остаётся неполным: сервер закроет соединение, а клиент увидит обрыв посреди тела
    (при этом uvicorn пишет в лог «returned without completing response»: так и задумано).
    """
    left: int | None = None

    async def cut_send(message: Message) -> None:
        nonlocal left
        if message["type"] == "http.response.start":
            sizes = [
                int(v) for k, v in message.get("headers", []) if k.lower() == b"content-length"
            ]
            if sizes and sizes[0] >= 2:
                left = max(1, min(sizes[0] - 1, int(sizes[0] * fraction)))
            await send(message)
            return
        if message["type"] != "http.response.body" or left is None:
            await send(message)
            return
        if left <= 0:
            return  # уже оборвали: остальное молча отбрасываем
        body = message.get("body", b"")[:left]
        left -= len(body)
        await send({"type": message["type"], "body": body, "more_body": True})

    return cut_send


class ChaosMiddleware:
    """ASGI-middleware: запросы к сайту задерживаются, получают сбой, медленное или рваное тело."""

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
        if plan.truncate_fraction is not None:
            send = truncated(send, plan.truncate_fraction)
        if plan.body_bytes_per_s is not None:
            send = throttled(send, plan.body_bytes_per_s)
        if plan.ignore_range:
            headers = [(k, v) for k, v in scope["headers"] if k.lower() != b"range"]
            scope = {**scope, "headers": headers}
        await self.app(scope, receive, send)
