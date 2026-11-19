"""Схемы запросов и ответов API для фронта (задания, агенты). Агентские схемы лежат в shared."""

from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from shared.protocol import MAX_THREADS, CleanLine
from shared.statuses import ItemStatus, JobStatus, WorkerStatus

from coordinator.domain.enums import EventLevel, OperationResult
from coordinator.domain.limits import JobLimits


class ApiModel(BaseModel):
    """Неизвестные поля в запросе запрещены: опечатка не должна молча теряться."""

    model_config = ConfigDict(extra="forbid")


class JobWorkerRef(ApiModel):
    worker_id: int = Field(gt=0)
    threads: int | None = Field(default=None, gt=0, le=MAX_THREADS)


class JobCreateRequest(ApiModel):
    name: Annotated[CleanLine, Field(min_length=1, max_length=200)]
    range_start: int = Field(default=0, ge=0)
    range_end: int | None = Field(default=None, ge=0)
    chunk_size: int = Field(default=1000, gt=0, le=1_000_000)
    limits: JobLimits = Field(default_factory=JobLimits)
    workers: list[JobWorkerRef] = Field(default_factory=list, max_length=100)
    first_chunks: int = Field(default=10, ge=1, le=1000)
    autostart: bool = False


class JobWorkerOut(ApiModel):
    worker_id: int
    threads: int | None


class JobOut(ApiModel):
    id: int
    name: str
    range_start: int
    range_end: int | None
    status: JobStatus
    chunk_size: int
    limits: JobLimits
    workers: list[JobWorkerOut]
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    updated_at: datetime


class JobProgress(ApiModel):
    ids_total: int | None
    ids_processed: int
    percent: float | None
    chunks: dict[str, int]
    items: dict[str, int]


class JobDetail(JobOut):
    progress: JobProgress


class JobPage(ApiModel):
    items: list[JobDetail]
    total: int
    limit: int
    offset: int


class JobPatchRequest(ApiModel):
    """Частичное изменение: присланные поля меняются, `null` в лимите снимает ограничение."""

    name: Annotated[CleanLine, Field(min_length=1, max_length=200)] | None = None
    limits: JobLimits | None = None


class ItemOut(ApiModel):
    external_id: int
    status: ItemStatus
    http_status: int | None
    attempts: int
    error: str | None
    title: str | None
    page_url: str | None
    file_url: str | None
    mime: str | None
    size: int | None
    file_path: str | None
    file_size: int | None
    sha256: str | None


class ItemPage(ApiModel):
    items: list[ItemOut]
    total: int
    limit: int
    offset: int


class MediaOut(ApiModel):
    """Скачанное видео для страницы «Загрузки»."""

    external_id: int
    title: str | None
    size: int
    sha256: str
    available: bool
    worker: str | None
    thumbnail_url: str | None
    downloaded_at: datetime
    uploaded_at: datetime | None


class MediaPage(ApiModel):
    items: list[MediaOut]
    total: int
    limit: int
    offset: int


class StorageOut(ApiModel):
    """Занятое место в хранилище видео: по размерам видео из каталога (превью не считаются)."""

    used_bytes: int
    total_bytes: int | None
    videos: int


class MediaPlayOut(ApiModel):
    """Ссылка на просмотр: относительная (`/s3/...`), браузер берёт её от адреса страницы."""

    url: str
    mime: str
    expires_in: int


class RetryOut(ApiModel):
    items_reset: int
    chunks_created: int
    chunks_reset: int
    skipped: int


class EventOut(ApiModel):
    id: int
    ts: datetime
    level: EventLevel
    result: OperationResult
    operation: str
    job_id: int | None
    worker_id: int | None
    chunk_id: int | None
    external_id: int | None
    error_code: str | None
    message: str | None
    details: dict[str, Any] | None


class EventPage(ApiModel):
    items: list[EventOut]
    total: int
    limit: int
    offset: int


class WorkerOut(ApiModel):
    id: int
    name: str
    version: str | None
    status: WorkerStatus
    last_heartbeat: datetime | None
    threads: int
    disk_free: int | None
    live: dict[str, Any] | None


class WorkerPatchRequest(ApiModel):
    threads: int | None = Field(default=None, gt=0, le=MAX_THREADS)
    enabled: bool | None = None


class JobWorkerRequest(ApiModel):
    threads: int | None = Field(default=None, gt=0, le=MAX_THREADS)


class RotateTokenOut(ApiModel):
    rotated: bool = True
    grace_s: float


class LoginRequest(ApiModel):
    username: Annotated[str, Field(min_length=1, max_length=100)]
    password: Annotated[str, Field(min_length=1, max_length=1024, repr=False)]


class UserOut(ApiModel):
    id: int
    username: str
    roles: list[str]
    csrf_token: str


class AuditOut(ApiModel):
    id: int
    ts: datetime
    user_id: int | None
    username: str | None
    action: str
    target_type: str | None
    target_id: str | None
    result: OperationResult
    ip: str | None
    details: dict[str, Any] | None

    @field_validator("ip", mode="before")
    @classmethod
    def _ip_as_text(cls, value: object) -> object:
        return None if value is None else str(value)


class AuditPage(ApiModel):
    items: list[AuditOut]
    total: int
    limit: int
    offset: int
