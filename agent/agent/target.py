"""HTTP-клиент цели (мок или, после явного разрешения, настоящий сайт).

Правила, которые клиент держит сам, а не оставляет вызывающему коду:
- перед КАЖДЫМ запросом, включая каждый шаг редиректа, хост проверяется по ALLOWED_TARGET_HOSTS:
  редирект на чужой хост не выполняется, даже если адрес дал сам сервер;
- перед каждым запросом берётся токен лимитера (если он задан): редиректы тоже считаются запросами;
- маленькие ответы (страница, плейлист) читаются с потолком по размеру, чтобы ответ-«бомба» не съел
  память; большие (сегменты) отдаются потоком;
- ошибки статуса (404, 403, 429, 5xx) не исключения: статус возвращается вызывающему, а решает
  `checker`. Исключения только для запрещённого адреса, обрыва связи и слишком большого ответа.
"""

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin

import httpx
from shared.config import TargetNotAllowedError, check_target_url

from agent import metrics
from agent.breaker import AgentStoppingError, Breaker

logger = logging.getLogger("agent.target")

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 3
MAX_BODY_BYTES = 2 * 1024 * 1024  # страница или плейлист на несколько МБ уже подозрительны
USER_AGENT = "video-discovery-lab/0.1 (student project)"
DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class TargetUnavailableError(Exception):
    """Цель не отвечает: обрыв связи, тайм-аут, сброс соединения."""


class TooManyRedirectsError(Exception):
    """Цепочка редиректов длиннее допустимой."""


class ResponseTooLargeError(Exception):
    """Тело ответа больше допустимого потолка."""


class Limiter(Protocol):
    """Лимитер запросов в секунду: `acquire()` возвращается, когда запрос разрешён."""

    async def acquire(self) -> None: ...


@dataclass(frozen=True)
class TargetResponse:
    status: int
    url: str  # адрес после редиректов
    headers: httpx.Headers
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


def make_http_client(
    timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
    worker_id: str | None = None,
) -> httpx.AsyncClient:
    """Клиент для цели: без автоматических редиректов (их ведёт TargetClient) и без cookie.

    `transport` нужен тестам, чтобы не ходить в сеть. `worker_id` уходит заголовком
    `X-Worker-Id`: так мок считает запросы по агентам; настоящему сайту его не передаём.
    """
    headers = {"User-Agent": USER_AGENT}
    if worker_id is not None:
        headers["X-Worker-Id"] = worker_id
    return httpx.AsyncClient(
        timeout=timeout,
        transport=transport,
        follow_redirects=False,
        headers=headers,
        cookies=httpx.Cookies(),
    )


class TargetClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        limiter: Limiter | None = None,
        breaker: Breaker | None = None,
    ) -> None:
        self._http = http
        self._limiter = limiter
        self._breaker = breaker  # аварийный стоп при серии 429 или 403 (настоящий сайт)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _send(self, url: str, headers: dict[str, str] | None = None) -> httpx.Response:
        """Один запрос без чтения тела: проверка хоста, аварийный стоп, токен лимитера, отправка."""
        check_target_url(url)  # TargetNotAllowedError: запрос не уходит
        if self._breaker is not None:
            try:
                await self._breaker.before_request()
            except AgentStoppingError as exc:
                raise TargetUnavailableError("target unavailable: the agent is stopping") from exc
        if self._limiter is not None:
            await self._limiter.acquire()
        started = time.perf_counter()
        try:
            request = self._http.build_request("GET", url, headers=headers)
            response = await self._http.send(request, stream=True)
        except httpx.TransportError as exc:
            self._report(None)
            raise TargetUnavailableError(f"target unavailable: {type(exc).__name__}") from exc
        metrics.TARGET_DURATION.observe(time.perf_counter() - started)
        self._report(response.status_code)
        return response

    def _report(self, status: int | None) -> None:
        """Итог запроса метрикам, лимитеру (AIMD) и предохранителю, если они их принимают."""
        metrics.TARGET_REQUESTS.labels("error" if status is None else str(status)).inc()
        report = getattr(self._limiter, "report", None)
        if report is not None:
            report(status)
        if self._breaker is not None:
            self._breaker.record(status)

    @asynccontextmanager
    async def stream(
        self, url: str, headers: dict[str, str] | None = None
    ) -> AsyncIterator[httpx.Response]:
        """Ответ с телом потоком, после редиректов. Тело читает вызывающий (сегменты)."""
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            response = await self._send(current, headers)
            location = response.headers.get("location")
            if response.status_code in REDIRECT_STATUSES and location:
                await response.aclose()
                current = urljoin(current, location)  # хост проверит следующий _send
                continue
            try:
                yield response
            finally:
                await response.aclose()
            return
        raise TooManyRedirectsError(f"more than {MAX_REDIRECTS} redirects")

    async def get(self, url: str, *, max_bytes: int = MAX_BODY_BYTES) -> TargetResponse:
        """Небольшой ответ целиком (страница, плейлист) с потолком по размеру."""
        async with self.stream(url) as response:
            declared = response.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                raise ResponseTooLargeError(f"response is larger than {max_bytes} bytes")
            body = bytearray()
            try:
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise ResponseTooLargeError(f"response is larger than {max_bytes} bytes")
            except httpx.TransportError as exc:
                raise TargetUnavailableError(f"target unavailable: {type(exc).__name__}") from exc
            return TargetResponse(
                response.status_code, str(response.url), response.headers, bytes(body)
            )


__all__ = [
    "MAX_BODY_BYTES",
    "MAX_REDIRECTS",
    "Limiter",
    "ResponseTooLargeError",
    "TargetClient",
    "TargetNotAllowedError",
    "TargetResponse",
    "TargetUnavailableError",
    "TooManyRedirectsError",
    "make_http_client",
]
