"""Жизненный цикл задания: статус меняется только здесь и только по таблице переходов (6.01).

Сервис работает в транзакции вызывающего кода и сам ничего не коммитит. Строка задания
блокируется (`FOR UPDATE`), поэтому два одновременных запроса (например, `pause` и `stop`)
выполняются по очереди, и второй видит уже новый статус.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from shared.protocol import MAX_THREADS
from shared.statuses import JobStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Job, JobWorker, Worker
from coordinator.db.repo import chunks, events
from coordinator.domain.chunking import (
    MAX_CHUNKS_AT_ONCE,
    ChunkingError,
    chunk_count,
    next_chunks,
    split_range,
)
from coordinator.domain.enums import EventLevel, OperationResult
from coordinator.domain.limits import JobLimits
from coordinator.domain.ranges import IdRange
from coordinator.domain.states import JOB, InvalidTransitionError

# Статусы, в которых задание больше не выполняется: время окончания ставится один раз.
_FINISHED = frozenset({JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.STOPPED})


class JobNotFoundError(LookupError):
    def __init__(self, job_id: int) -> None:
        super().__init__(f"job {job_id} not found")
        self.job_id = job_id


async def get_for_update(session: AsyncSession, job_id: int) -> Job:
    job = await session.scalar(
        select(Job)
        .where(Job.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise JobNotFoundError(job_id)
    return job


async def transition(
    session: AsyncSession,
    job_id: int,
    new: JobStatus,
    *,
    reason: str | None = None,
    user_id: int | None = None,
) -> Job:
    """Переводит задание в `new`, если таблица `JOB` это разрешает.

    Повтор того же статуса ничего не делает (запрос можно безопасно повторить). Запрещённый
    переход даёт `InvalidTransitionError`, несуществующее задание `JobNotFoundError`.
    Каждый настоящий переход пишется в журнал событий.
    """
    job = await get_for_update(session, job_id)
    current = job.status
    if current is new:
        return job
    JOB.ensure(current, new)
    now = datetime.now(UTC)
    job.status = new
    if new is JobStatus.RUNNING and job.started_at is None:
        job.started_at = now
    if new in _FINISHED:
        job.finished_at = now
    elif new is JobStatus.RUNNING:
        job.finished_at = None  # возобновлённое задание снова не закончено
    await session.flush()
    await events.record(
        session,
        operation=f"job.{new.value}",
        result=OperationResult.FAILURE if new is JobStatus.FAILED else OperationResult.SUCCESS,
        level=EventLevel.ERROR if new is JobStatus.FAILED else EventLevel.INFO,
        job_id=job.id,
        message=reason or f"{current.value} -> {new.value}",
        details={"from": current.value, "to": new.value, "user_id": user_id},
    )
    return job


class JobValidationError(ValueError):
    """Параметры задания неверны: сообщение можно показать пользователю."""


@dataclass(frozen=True)
class WorkerAssignment:
    """Агент задания и его потоки именно для этого задания (None: общие потоки)."""

    worker_id: int
    threads: int | None = None


async def create_job(
    session: AsyncSession,
    id_range: IdRange,
    *,
    name: str,
    chunk_size: int = 1000,
    limits: JobLimits | None = None,
    workers: Sequence[WorkerAssignment] = (),
    first_chunks: int = 10,
    autostart: bool = False,
    user_id: int | None = None,
) -> tuple[Job, int]:
    """Создаёт задание, список его агентов и блоки. Возвращает (задание, сколько блоков).

    Конечный диапазон режется целиком, у бесконечного и огромного создаются `first_chunks` блоков,
    остальные дорежет producer. Список агентов пуст значит «открыто всем». Задание создаётся в
    статусе
    `created`; с `autostart` сразу проходит `validating` и становится `running`.
    """
    name = name.strip()
    if not name:
        raise JobValidationError("name must not be empty")
    if first_chunks < 1:
        raise JobValidationError("first_chunks must be at least 1")
    try:
        total = chunk_count(id_range, chunk_size)
        # бесконечный и огромный диапазоны режутся порциями, остальное дорежет producer
        specs = (
            next_chunks(id_range, chunk_size, first_chunks)
            if total is None or total > MAX_CHUNKS_AT_ONCE
            else split_range(id_range, chunk_size)
        )
    except ChunkingError as exc:
        raise JobValidationError(str(exc)) from exc
    await _check_workers(session, workers)

    job = Job(
        name=name,
        range_start=id_range.start,
        range_end=id_range.end,
        status=JobStatus.CREATED,
        chunk_size=chunk_size,
        limits=(limits or JobLimits()).to_json(),
    )
    session.add(job)
    await session.flush()
    session.add_all(
        JobWorker(job_id=job.id, worker_id=w.worker_id, threads=w.threads) for w in workers
    )
    created = await chunks.create_many(session, job.id, specs)
    await events.record(
        session,
        operation="job.created",
        result=OperationResult.SUCCESS,
        job_id=job.id,
        message=f"range {id_range}, {created} chunks of {chunk_size}",
        details={"user_id": user_id},
    )
    if autostart:
        await transition(session, job.id, JobStatus.VALIDATING, user_id=user_id)
        job = await transition(session, job.id, JobStatus.RUNNING, user_id=user_id)
    return job, created


async def _check_workers(session: AsyncSession, workers: Sequence[WorkerAssignment]) -> None:
    ids = [w.worker_id for w in workers]
    if len(set(ids)) != len(ids):
        raise JobValidationError("a worker is listed twice")
    for w in workers:
        if w.threads is not None and not 1 <= w.threads <= MAX_THREADS:
            raise JobValidationError(f"threads must be between 1 and {MAX_THREADS}")
    if not ids:
        return
    known = set(await session.scalars(select(Worker.id).where(Worker.id.in_(ids))))
    missing = sorted(set(ids) - known)
    if missing:
        raise JobValidationError(f"unknown workers: {missing}")


__all__ = [
    "InvalidTransitionError",
    "JobNotFoundError",
    "JobValidationError",
    "WorkerAssignment",
    "create_job",
    "get_for_update",
    "transition",
]
