"""Системный журнал событий. Коммитит вызывающий код, не репозиторий."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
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


@dataclass(frozen=True)
class EventFilter:
    levels: tuple[EventLevel, ...] = ()
    results: tuple[OperationResult, ...] = ()
    operation: str | None = None  # точное имя операции, например chunk_reclaimed
    worker_id: int | None = None
    chunk_id: int | None = None
    external_id: int | None = None
    ts_from: datetime | None = None
    ts_to: datetime | None = None


def _filtered(job_id: int, flt: EventFilter):  # type: ignore[no-untyped-def]
    query = select(Event).where(Event.job_id == job_id)
    if flt.levels:
        query = query.where(Event.level.in_(flt.levels))
    if flt.results:
        query = query.where(Event.result.in_(flt.results))
    if flt.operation is not None:
        query = query.where(Event.operation == flt.operation)
    if flt.worker_id is not None:
        query = query.where(Event.worker_id == flt.worker_id)
    if flt.chunk_id is not None:
        query = query.where(Event.chunk_id == flt.chunk_id)
    if flt.external_id is not None:
        query = query.where(Event.external_id == flt.external_id)
    if flt.ts_from is not None:
        query = query.where(Event.ts >= flt.ts_from)
    if flt.ts_to is not None:
        query = query.where(Event.ts <= flt.ts_to)
    return query


async def list_for_job(
    session: AsyncSession, job_id: int, flt: EventFilter, *, limit: int, offset: int
) -> tuple[list[Event], int]:
    """События задания от новых к старым и их общее число под фильтром."""
    query = _filtered(job_id, flt)
    newest_first = query.order_by(Event.ts.desc(), Event.id.desc()).limit(limit).offset(offset)
    rows = (await session.scalars(newest_first)).all()
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    return list(rows), int(total or 0)
