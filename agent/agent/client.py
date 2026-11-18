"""HTTP-клиент координатора: схемы из shared/protocol.py, повторы с тем же idempotency_key.

Каждый логический вызов получает свой `idempotency_key`, и при временном сбое (обрыв сети, 429,
5xx) тот же вызов повторяется с тем же ключом: координатор вернёт прежний ответ, а не выполнит
запрос второй раз. Ошибки уровня протокола (401, 403, 404, 409, 422) не повторяются, они
превращаются в исключения. Токен и ключ регистрации в логи и сообщения об ошибках не попадают.
"""

import asyncio
import logging
import random
import uuid
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError
from shared.protocol import (
    ActiveDownload,
    CompleteRequest,
    DownloadClaimRequest,
    DownloadClaimResponse,
    DownloadDoneRequest,
    ErrorResponse,
    FailRequest,
    HeartbeatRequest,
    HeartbeatResponse,
    ItemResult,
    LeaseRequest,
    LeaseResponse,
    OkResponse,
    ProgressRequest,
    ProgressResponse,
    QueuedDownloadsRequest,
    QueuedDownloadsResponse,
    RegisterRequest,
    RegisterResponse,
    ResourceSnapshot,
    UploadDoneRequest,
)

from shared import logs

logger = logging.getLogger("agent.client")

T = TypeVar("T", bound=BaseModel)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


class CoordinatorError(Exception):
    """Координатор ответил ошибкой. Сообщение безопасно показывать и писать в лог."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(f"{status} {code}: {detail}")
        self.status, self.code, self.detail = status, code, detail


class UnauthorizedError(CoordinatorError):
    """401 или 403: токен не подходит. Агент должен зарегистрироваться заново."""


class ConflictError(CoordinatorError):
    """409: блок или загрузка уже не принадлежат агенту, либо блок закрыт рано."""


class TransientError(Exception):
    """Координатор недоступен или отвечает сбоем и после всех повторов."""


class CoordinatorClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        enrollment_key: str,
        attempts: int = 4,
        backoff_base: float = 0.5,
        backoff_max: float = 5.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._http = http
        self._enrollment_key = enrollment_key
        self._attempts = attempts
        self._backoff_base, self._backoff_max = backoff_base, backoff_max
        self._sleep = sleep
        self._rng = rng or random.Random()
        self.worker_id: int | None = None
        self._token: str | None = None
        self.heartbeat_interval_s: float = 5.0

    def __repr__(self) -> str:
        return (
            f"CoordinatorClient(worker_id={self.worker_id}, registered={self._token is not None})"
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- низкий уровень --------------------------------------------------------------------

    def _delay(self, attempt: int) -> float:
        base = min(self._backoff_max, self._backoff_base * 2**attempt)
        return base + self._rng.uniform(0, base / 4)

    @staticmethod
    def _error(response: httpx.Response) -> CoordinatorError:
        try:
            body = ErrorResponse.model_validate(response.json())
            code, detail = body.code, body.detail
        except (ValueError, ValidationError):
            code, detail = "unexpected_response", f"HTTP {response.status_code}"
        status = response.status_code
        if status in {401, 403}:
            return UnauthorizedError(status, code, detail)
        if status == 409:
            return ConflictError(status, code, detail)
        return CoordinatorError(status, code, detail)

    async def _post(
        self,
        path: str,
        body: BaseModel,
        response_model: type[T],
        *,
        headers: dict[str, str] | None = None,
    ) -> T:
        payload = body.model_dump(mode="json", exclude_none=True)
        last: Exception | None = None
        for attempt in range(self._attempts):
            if attempt:
                await self._sleep(self._delay(attempt - 1))
            try:
                response = await self._http.post(path, json=payload, headers=headers)
            except httpx.TransportError as exc:
                last = exc
                logger.warning(
                    "coordinator %s: %s (attempt %d)", path, type(exc).__name__, attempt + 1
                )
                continue
            if response.status_code in RETRY_STATUSES:
                last = CoordinatorError(response.status_code, "retry", "temporary failure")
                logger.warning(
                    "coordinator %s: HTTP %d (attempt %d)", path, response.status_code, attempt + 1
                )
                continue
            if response.is_error:
                raise self._error(response)
            try:
                return response_model.model_validate(response.json())
            except (ValueError, ValidationError) as exc:
                raise CoordinatorError(
                    response.status_code, "unexpected_response", "malformed response body"
                ) from exc
        raise TransientError(f"coordinator unavailable after {self._attempts} attempts") from last

    def _auth(self) -> dict[str, str]:
        if self._token is None or self.worker_id is None:
            raise RuntimeError("the agent is not registered yet")
        return {"Authorization": f"Bearer {self._token}"}

    async def _agent_post(self, action: str, body: BaseModel, response_model: type[T]) -> T:
        headers = self._auth()
        return await self._post(
            f"/api/workers/{self.worker_id}/{action}", body, response_model, headers=headers
        )

    @staticmethod
    def new_key() -> str:
        return uuid.uuid4().hex

    # --- вызовы протокола ------------------------------------------------------------------

    async def register(
        self,
        name: str,
        threads: int,
        version: str | None = None,
        resources: ResourceSnapshot | None = None,
    ) -> RegisterResponse:
        request = RegisterRequest(
            idempotency_key=self.new_key(),
            name=name,
            threads=threads,
            version=version,
            resources=resources,
        )
        response = await self._post(
            "/api/workers/register",
            request,
            RegisterResponse,
            headers={"X-Enrollment-Key": self._enrollment_key},
        )
        self.worker_id, self._token = response.worker_id, response.token
        logs.register_secret(self._token)  # токен не попадёт в логи ни в каком виде
        self.heartbeat_interval_s = response.heartbeat_interval_s
        return response

    async def heartbeat(
        self,
        resources: ResourceSnapshot | None = None,
        downloads: list[ActiveDownload] | None = None,
    ) -> HeartbeatResponse:
        request = HeartbeatRequest(
            idempotency_key=self.new_key(), resources=resources, downloads=downloads or []
        )
        response = await self._agent_post("heartbeat", request, HeartbeatResponse)
        if response.new_token:  # ротация: дальше подписываемся новым токеном
            self._token = response.new_token
            logs.register_secret(self._token)
        return response

    async def lease(self) -> LeaseResponse:
        return await self._agent_post(
            "lease", LeaseRequest(idempotency_key=self.new_key()), LeaseResponse
        )

    async def progress(
        self, chunk_id: int, results: list[ItemResult], next_id: int
    ) -> ProgressResponse:
        request = ProgressRequest(
            idempotency_key=self.new_key(), chunk_id=chunk_id, results=results, next_id=next_id
        )
        return await self._agent_post("progress", request, ProgressResponse)

    async def complete(self, chunk_id: int) -> OkResponse:
        request = CompleteRequest(idempotency_key=self.new_key(), chunk_id=chunk_id)
        return await self._agent_post("complete", request, OkResponse)

    async def fail(self, chunk_id: int, reason: str, *, cancelled: bool = False) -> OkResponse:
        request = FailRequest(
            idempotency_key=self.new_key(), chunk_id=chunk_id, reason=reason, cancelled=cancelled
        )
        return await self._agent_post("fail", request, OkResponse)

    async def claim_download(self, item_id: int) -> DownloadClaimResponse:
        request = DownloadClaimRequest(idempotency_key=self.new_key(), item_id=item_id)
        return await self._agent_post("downloads/claim", request, DownloadClaimResponse)

    async def queued_downloads(self, limit: int) -> QueuedDownloadsResponse:
        """Видео без хозяина, которые координатор готов отдать этому агенту (5.16a)."""
        request = QueuedDownloadsRequest(idempotency_key=self.new_key(), limit=limit)
        return await self._agent_post("downloads/queued", request, QueuedDownloadsResponse)

    async def upload_done(
        self, external_id: int, key: str, size: int, sha256: str, *, thumb_key: str | None = None
    ) -> OkResponse:
        """Сообщает, что видео залито в S3 (11.05); повтор безвреден."""
        request = UploadDoneRequest(
            idempotency_key=self.new_key(),
            external_id=external_id,
            key=key,
            size=size,
            sha256=sha256,
            thumb_key=thumb_key,
        )
        return await self._agent_post("uploads/done", request, OkResponse)

    async def download_done(
        self, download_id: int, path: str, size: int, sha256: str
    ) -> OkResponse:
        request = DownloadDoneRequest(
            idempotency_key=self.new_key(),
            download_id=download_id,
            path=path,
            size=size,
            sha256=sha256,
        )
        return await self._agent_post("downloads/done", request, OkResponse)
