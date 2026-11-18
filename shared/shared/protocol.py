"""Схемы запросов и ответов между агентом и координатором (таблица «Для агента» в PLAN.md).

Все POST агента несут `idempotency_key`: повтор с тем же ключом возвращает тот же ответ.
Текст от агента проходит очистку: Postgres не принимает NUL в TEXT, а одиночные суррогаты
Unicode ломают кодирование в UTF-8, поэтому такие символы вырезаются ещё до записи в БД.
"""

import re
from collections.abc import Callable
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from shared.statuses import ItemStatus

# C0 (кроме \t \n \r), DEL, C1 и одиночные суррогаты
# Больше потоков на одного агента не бывает: предел и для регистрации, и для смены координатором
MAX_THREADS = 1024

_UNSAFE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
_WHITESPACE_CONTROLS = re.compile(r"[\t\n\r]")


def clean_text(value: str) -> str:
    """Многострочный текст: вырезает управляющие символы, переводы строк и табуляции остаются."""
    return _UNSAFE.sub("", value)


def clean_line(value: str) -> str:
    """Однострочный текст (название, путь, URL): переводы строк и табуляции становятся пробелами."""
    return _UNSAFE.sub("", _WHITESPACE_CONTROLS.sub(" ", value))


def _before(cleaner: Callable[[str], str]) -> BeforeValidator:
    def run(value: object) -> object:
        # не строки отдаём как есть: тип проверит сам pydantic
        return cleaner(value) if isinstance(value, str) else value

    return BeforeValidator(run)


# Очистка идёт до проверок длины: ограничения считаются по уже очищенному тексту
CleanText = Annotated[str, _before(clean_text)]
CleanLine = Annotated[str, _before(clean_line)]


class ProtocolModel(BaseModel):
    """Неизвестные поля запрещены: опечатка в имени поля не должна молча теряться."""

    model_config = ConfigDict(extra="forbid")


class AgentRequest(ProtocolModel):
    """Тело любого POST агента."""

    idempotency_key: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
    ]


class OkResponse(ProtocolModel):
    ok: bool = True


class ErrorResponse(ProtocolModel):
    """Тело ошибки (409, 401, 422 и т. д.): код для программы, сообщение для человека."""

    code: str
    detail: str


class Command(StrEnum):
    """Команды координатора агенту в ответе на heartbeat."""

    PAUSE = "pause"
    CANCEL = "cancel"


class ResourceSnapshot(ProtocolModel):
    """Снимок ресурсов агента (psutil, задача 4.04). Всё необязательное: агент шлёт, что смог."""

    cpu_percent: Annotated[float, Field(ge=0)] | None = None
    load_avg: Annotated[tuple[float, float, float], Field()] | None = None
    memory_used: Annotated[int, Field(ge=0)] | None = None
    memory_total: Annotated[int, Field(ge=0)] | None = None
    swap_used: Annotated[int, Field(ge=0)] | None = None
    swap_total: Annotated[int, Field(ge=0)] | None = None
    disk_used: Annotated[int, Field(ge=0)] | None = None
    disk_total: Annotated[int, Field(ge=0)] | None = None
    # свободно агенту (psutil free, с учётом резерва ФС): по нему координатор решает, давать ли блок
    disk_free: Annotated[int, Field(ge=0)] | None = None
    net_bytes_sent: Annotated[int, Field(ge=0)] | None = None
    net_bytes_recv: Annotated[int, Field(ge=0)] | None = None
    disk_read_bytes: Annotated[int, Field(ge=0)] | None = None
    disk_write_bytes: Annotated[int, Field(ge=0)] | None = None
    open_files: Annotated[int, Field(ge=0)] | None = None
    uptime_seconds: Annotated[float, Field(ge=0)] | None = None


class ActiveDownload(ProtocolModel):
    item_id: Annotated[int, Field(ge=0)]
    bytes_done: Annotated[int, Field(ge=0)] = 0


# --- register -------------------------------------------------------------------------------


class RegisterRequest(AgentRequest):
    name: Annotated[CleanLine, Field(min_length=1, max_length=100)]
    version: Annotated[CleanLine, Field(max_length=50)] | None = None
    threads: Annotated[int, Field(gt=0, le=MAX_THREADS)]
    resources: ResourceSnapshot | None = None


class RegisterResponse(ProtocolModel):
    worker_id: int
    token: str  # выдаётся один раз, в БД хранится только хеш
    heartbeat_interval_s: Annotated[float, Field(gt=0)]


# --- heartbeat ------------------------------------------------------------------------------


class HeartbeatRequest(AgentRequest):
    resources: ResourceSnapshot | None = None
    downloads: Annotated[list[ActiveDownload], Field(max_length=1024)] = Field(default_factory=list)


class HeartbeatResponse(ProtocolModel):
    rps_quota: Annotated[float, Field(gt=0)]
    threads: Annotated[int, Field(gt=0, le=MAX_THREADS)]
    commands: list[Command] = Field(default_factory=list)
    # Ротация токена (6.14): новый токен, на который агент переходит; приходит, пока агент
    # подписывается прежним. Токен нельзя писать в лог.
    new_token: str | None = Field(default=None, min_length=1, max_length=512, repr=False)


# --- lease ----------------------------------------------------------------------------------


class LeaseRequest(AgentRequest):
    pass


class ChunkLease(ProtocolModel):
    chunk_id: int
    start: Annotated[int, Field(ge=0)]
    end: Annotated[int, Field(ge=0)]
    next_id: Annotated[int, Field(ge=0)]
    lease_until: AwareDatetime

    @model_validator(mode="after")
    def _check_range(self) -> Self:
        if self.start > self.end:
            raise ValueError("start must not exceed end")
        if not self.start <= self.next_id <= self.end + 1:
            raise ValueError("next_id must lie within [start, end + 1]")
        return self


class LeaseResponse(ProtocolModel):
    """Либо блок, либо «подожди N секунд»: ровно одно из двух."""

    chunk: ChunkLease | None = None
    wait_s: Annotated[float, Field(gt=0)] | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if (self.chunk is None) == (self.wait_s is None):
            raise ValueError("exactly one of chunk and wait_s must be set")
        return self


# --- progress -------------------------------------------------------------------------------


class ItemResult(ProtocolModel):
    """Результат проверки одного id. Текстовые поля очищены от NUL и управляющих символов."""

    external_id: Annotated[int, Field(ge=0)]
    status: ItemStatus
    http_status: Annotated[int, Field(ge=100, le=599)] | None = None
    title: Annotated[CleanLine, Field(max_length=2000)] | None = None
    page_url: Annotated[CleanLine, Field(max_length=2048)] | None = None
    file_url: Annotated[CleanLine, Field(max_length=2048)] | None = None
    poster_url: Annotated[CleanLine, Field(max_length=2048)] | None = None
    mime: Annotated[CleanLine, Field(max_length=100)] | None = None
    size: Annotated[int, Field(ge=0)] | None = None
    error: Annotated[CleanText, Field(max_length=2000)] | None = None


class ProgressRequest(AgentRequest):
    chunk_id: int
    results: Annotated[list[ItemResult], Field(max_length=500)]
    next_id: Annotated[int, Field(ge=0)]


class ProgressResponse(ProtocolModel):
    ok: bool = True
    lease_until: AwareDatetime | None = None  # аренда продлена вместе с прогрессом
    # external_id -> item_id для результатов `found` из пачки: по item_id агент просит скачивание
    item_ids: dict[int, int] = Field(default_factory=dict)


# --- downloads ------------------------------------------------------------------------------


class DownloadClaimRequest(AgentRequest):
    item_id: Annotated[int, Field(ge=0)]


class DownloadClaimResponse(ProtocolModel):
    granted: bool
    download_id: int | None = None  # есть, когда granted

    @model_validator(mode="after")
    def _id_only_when_granted(self) -> Self:
        if self.granted != (self.download_id is not None):
            raise ValueError("download_id must be set exactly when granted")
        return self


class QueuedDownloadsRequest(AgentRequest):
    """Агент без дела просит скачать то, что осталось без хозяина (5.16a)."""

    limit: Annotated[int, Field(ge=1, le=50)] = 10


class QueuedDownload(ProtocolModel):
    item_id: Annotated[int, Field(ge=0)]
    external_id: Annotated[int, Field(ge=0)]
    manifest_url: Annotated[CleanLine, Field(max_length=2048)]  # откуда качать (из метаданных)
    title: Annotated[CleanLine, Field(max_length=2000)] | None = None
    poster_url: Annotated[CleanLine, Field(max_length=2048)] | None = None


class QueuedDownloadsResponse(ProtocolModel):
    items: list[QueuedDownload] = Field(default_factory=list)


class DownloadDoneRequest(AgentRequest):
    download_id: int
    path: Annotated[CleanLine, Field(min_length=1, max_length=4096)]
    size: Annotated[int, Field(ge=0)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class UploadDoneRequest(AgentRequest):
    """Агент залил видео в S3 (11.05). Файл определяется id видео и sha256, как лежит на томе."""

    external_id: Annotated[int, Field(ge=0)]
    size: Annotated[int, Field(ge=0)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    key: Annotated[CleanLine, Field(min_length=1, max_length=512)]
    # Ключ превью (кадр JPEG рядом с видео); None: превью нет (нет ffmpeg или не снялось)
    thumb_key: Annotated[CleanLine, Field(min_length=1, max_length=512)] | None = None


# --- complete / fail ------------------------------------------------------------------------


class CompleteRequest(AgentRequest):
    chunk_id: int


class FailRequest(AgentRequest):
    chunk_id: int
    reason: Annotated[CleanText, Field(min_length=1, max_length=1000)]
    # Блок брошен по команде координатора (задание останавливают), не из-за сбоя: без траты попытки
    cancelled: bool = False


__all__ = [
    "ActiveDownload",
    "AgentRequest",
    "ChunkLease",
    "Command",
    "CompleteRequest",
    "DownloadClaimRequest",
    "DownloadClaimResponse",
    "DownloadDoneRequest",
    "ErrorResponse",
    "FailRequest",
    "HeartbeatRequest",
    "HeartbeatResponse",
    "ItemResult",
    "LeaseRequest",
    "LeaseResponse",
    "OkResponse",
    "ProgressRequest",
    "ProgressResponse",
    "ProtocolModel",
    "RegisterRequest",
    "RegisterResponse",
    "ResourceSnapshot",
    "UploadDoneRequest",
    "clean_line",
    "clean_text",
]
