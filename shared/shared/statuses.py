"""Статусы заданий, блоков диапазона и элементов (значения хранятся в БД как строки)."""

from enum import StrEnum


class JobStatus(StrEnum):
    CREATED = "created"
    VALIDATING = "validating"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    STOPPING = "stopping"
    STOPPED = "stopped"
    COMPLETED = "completed"
    FAILED = "failed"


class WorkerStatus(StrEnum):
    ONLINE = "online"  # шлёт heartbeat
    OFFLINE = "offline"  # heartbeat пропал или агент ещё не регистрировался
    DISABLED = "disabled"  # отключён оператором, блоков не получает


class ChunkStatus(StrEnum):
    PENDING = "pending"  # свободен, ждёт агента
    LEASED = "leased"  # выдан агенту в аренду
    DONE = "done"  # полностью обработан
    FAILED = "failed"  # агент не смог обработать (fail)


class DownloadStatus(StrEnum):
    DOWNLOADING = "downloading"  # агент получил claim и качает
    COMPLETED = "completed"  # файл проверен и сохранён
    FAILED = "failed"  # ошибка или агент пропал (reaper)


class ItemStatus(StrEnum):
    PENDING = "pending"
    CHECKING = "checking"
    NOT_FOUND = "not_found"
    FOUND = "found"
    DOWNLOAD_QUEUED = "download_queued"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FORBIDDEN = "forbidden"
    RATE_LIMITED = "rate_limited"
    RETRY_WAIT = "retry_wait"
    FAILED = "failed"
    CANCELLED = "cancelled"
