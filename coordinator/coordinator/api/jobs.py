"""API заданий для фронта: создание, карточка и управление (этап 6)."""

from fastapi import APIRouter, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.api.deps import SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.schemas import JobCreateRequest, JobOut, JobWorkerOut
from coordinator.db.models import Job, JobWorker
from coordinator.domain.limits import JobLimits
from coordinator.domain.ranges import IdRange, RangeError
from coordinator.services import jobs as jobs_service
from coordinator.services.jobs import JobValidationError, WorkerAssignment

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


async def job_out(session: AsyncSession, job: Job) -> JobOut:
    await session.refresh(job)  # created_at и updated_at проставляет база
    rows = await session.scalars(
        select(JobWorker).where(JobWorker.job_id == job.id).order_by(JobWorker.worker_id)
    )
    return JobOut(
        id=job.id,
        name=job.name,
        range_start=job.range_start,
        range_end=job.range_end,
        status=job.status,
        chunk_size=job.chunk_size,
        limits=JobLimits.from_json(job.limits),
        workers=[JobWorkerOut(worker_id=w.worker_id, threads=w.threads) for w in rows],
        started_at=job.started_at,
        finished_at=job.finished_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


@router.post("", response_model=JobOut, status_code=status.HTTP_201_CREATED)
async def create_job(body: JobCreateRequest, session: SessionDep) -> JobOut:
    """Создаёт задание и его первые блоки; с `autostart` задание сразу выполняется.

    Проверяются диапазон, размер блока, лимиты (схема `JobLimits`), агенты и потоки: индивидуальные
    потоки агента для задания важнее общих `limits.threads`.
    """
    try:
        id_range = IdRange(body.range_start, body.range_end)
        job, _ = await jobs_service.create_job(
            session,
            id_range,
            name=body.name,
            chunk_size=body.chunk_size,
            limits=body.limits,
            workers=[WorkerAssignment(w.worker_id, w.threads) for w in body.workers],
            first_chunks=body.first_chunks,
            autostart=body.autostart,
        )
    except (RangeError, JobValidationError) as exc:
        raise ApiError(422, "invalid_job", str(exc)) from exc
    return await job_out(session, job)
