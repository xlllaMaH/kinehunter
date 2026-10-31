"""Системный журнал событий. Коммитит вызывающий код, не репозиторий."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Event
from coordinator.domain.enums import EventLevel, OperationResult


async def record(
    session: AsyncSession,
    *,
    operation: str,
    result: OperationResult,
    level: EventLevel = EventLevel.INFO,
    job_id: int | None = None,
    worker_id: int | None = None,
    chunk_id: int | None = None,
    external_id: int | None = None,
    error_code: str | None = None,
    message: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Добавляет запись в журнал в транзакции вызывающего: откатится вместе с ней."""
    session.add(
        Event(
            operation=operation,
            result=result,
            level=level,
            job_id=job_id,
            worker_id=worker_id,
            chunk_id=chunk_id,
            external_id=external_id,
            error_code=error_code,
            message=message,
            details=details,
        )
    )
    await session.flush()
