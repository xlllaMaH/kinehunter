"""Жизненный цикл задания: статус меняется только здесь и только по таблице переходов (6.01).

Сервис работает в транзакции вызывающего кода и сам ничего не коммитит. Строка задания
блокируется (`FOR UPDATE`), поэтому два одновременных запроса (например, `pause` и `stop`)
выполняются по очереди, и второй видит уже новый статус.
"""

from datetime import UTC, datetime

from shared.statuses import JobStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Job
from coordinator.db.repo import events
from coordinator.domain.enums import EventLevel, OperationResult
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


__all__ = ["InvalidTransitionError", "JobNotFoundError", "get_for_update", "transition"]
