"""API заданий для фронта: создание, карточка и управление (этап 6)."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated

from fastapi import APIRouter, Query, status
from shared.statuses import JobStatus
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.api.deps import SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.schemas import (
    JobCreateRequest,
    JobDetail,
    JobPage,
    JobPatchRequest,
    JobProgress,
    JobWorkerOut,
)
from coordinator.db.models import Job, JobWorker
from coordinator.db.repo import jobs as jobs_repo
from coordinator.domain.limits import JobLimits
from coordinator.domain.ranges import IdRange, RangeError
from coordinator.domain.states import InvalidTransitionError
from coordinator.services import jobs as jobs_service
from coordinator.services.jobs import JobValidationError, WorkerAssignment

router = APIRouter(prefix="/api/jobs", tags=["jobs"])


def _progress(job: Job, raw: jobs_repo.Progress) -> JobProgress:
    total = None if job.range_end is None else job.range_end - job.range_start + 1
    percent = None if total is None else round(100 * min(raw.ids_processed, total) / total, 2)
    return JobProgress(
        ids_total=total,
        ids_processed=raw.ids_processed,
        percent=percent,
        chunks=raw.chunks,
        items=raw.items,
    )


async def job_details(session: AsyncSession, jobs: Sequence[Job]) -> list[JobDetail]:
    """Карточки заданий с прогрессом и агентами: по одному запросу на таблицу, а не на задание."""
    ids = [j.id for j in jobs]
    progress = await jobs_repo.progress_for(session, ids)
    assigned: dict[int, list[JobWorkerOut]] = {i: [] for i in ids}
    if ids:
        rows = await session.scalars(
            select(JobWorker).where(JobWorker.job_id.in_(ids)).order_by(JobWorker.worker_id)
        )
        for w in rows:
            assigned[w.job_id].append(JobWorkerOut(worker_id=w.worker_id, threads=w.threads))
    return [
        JobDetail(
            id=job.id,
            name=job.name,
            range_start=job.range_start,
            range_end=job.range_end,
            status=job.status,
            chunk_size=job.chunk_size,
            limits=JobLimits.from_json(job.limits),
            workers=assigned[job.id],
            started_at=job.started_at,
            finished_at=job.finished_at,
            created_at=job.created_at,
            updated_at=job.updated_at,
            progress=_progress(job, progress[job.id]),
        )
        for job in jobs
    ]


async def job_detail(session: AsyncSession, job: Job) -> JobDetail:
    await session.refresh(job)  # created_at и updated_at проставляет база
    return (await job_details(session, [job]))[0]


@router.post("", response_model=JobDetail, status_code=status.HTTP_201_CREATED)
async def create_job(body: JobCreateRequest, session: SessionDep) -> JobDetail:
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
    return await job_detail(session, job)


@router.get("", response_model=JobPage)
async def list_jobs(
    session: SessionDep,
    status_filter: Annotated[JobStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> JobPage:
    """Задания от новых к старым, с прогрессом; фильтр по статусу и постраничный вывод."""
    base = select(Job)
    count = select(func.count()).select_from(Job)
    if status_filter is not None:
        base = base.where(Job.status == status_filter)
        count = count.where(Job.status == status_filter)
    rows = (await session.scalars(base.order_by(Job.id.desc()).limit(limit).offset(offset))).all()
    total = int(await session.scalar(count) or 0)
    return JobPage(items=await job_details(session, rows), total=total, limit=limit, offset=offset)


@router.get("/{job_id}", response_model=JobDetail)
async def get_job(job_id: int, session: SessionDep) -> JobDetail:
    job = await session.get(Job, job_id)
    if job is None:
        raise ApiError(404, "job_not_found", f"job {job_id} not found")
    return await job_detail(session, job)


@router.patch("/{job_id}", response_model=JobDetail)
async def patch_job(job_id: int, body: JobPatchRequest, session: SessionDep) -> JobDetail:
    """Меняет лимиты (RPS, потоки, стоп-условия) и название на ходу.

    Агенты получат новые потоки и долю RPS в ответе на ближайший heartbeat.
    """
    patch = None if body.limits is None else body.limits.model_dump(exclude_unset=True)
    try:
        job = await jobs_service.update_job(session, job_id, name=body.name, limits_patch=patch)
    except jobs_service.JobNotFoundError as exc:
        raise ApiError(404, "job_not_found", str(exc)) from exc
    except JobValidationError as exc:
        raise ApiError(422, "invalid_job", str(exc)) from exc
    except jobs_service.JobConflictError as exc:
        raise ApiError(409, "job_state_conflict", str(exc)) from exc
    return await job_detail(session, job)


def _conflict(exc: Exception) -> ApiError:
    return ApiError(409, "invalid_transition", str(exc))


async def _run_action(
    session: AsyncSession, job_id: int, action: Callable[..., Awaitable[Job]]
) -> JobDetail:
    try:
        job = await action(session, job_id)
    except jobs_service.JobNotFoundError as exc:
        raise ApiError(404, "job_not_found", str(exc)) from exc
    except (InvalidTransitionError, jobs_service.JobConflictError) as exc:
        raise _conflict(exc) from exc
    return await job_detail(session, job)


@router.post("/{job_id}/start", response_model=JobDetail)
async def start_job(job_id: int, session: SessionDep) -> JobDetail:
    """Запускает созданное задание: оно становится running, агенты начинают брать блоки."""
    return await _run_action(session, job_id, jobs_service.start_job)


@router.post("/{job_id}/resume", response_model=JobDetail)
async def resume_job(job_id: int, session: SessionDep) -> JobDetail:
    """Возобновляет приостановленное или остановленное задание с сохранённого места."""
    return await _run_action(session, job_id, jobs_service.resume_job)


@router.post("/{job_id}/pause", response_model=JobDetail)
async def pause_job(job_id: int, session: SessionDep) -> JobDetail:
    """Мягкая пауза: новые блоки не выдаются, идущие агенты дорабатывают."""
    return await _run_action(session, job_id, jobs_service.pause_job)


@router.post("/{job_id}/stop", response_model=JobDetail)
async def stop_job(job_id: int, session: SessionDep) -> JobDetail:
    """Жёсткая остановка: агенты бросают блоки по команде cancel, место сохраняется (next_id)."""
    return await _run_action(session, job_id, jobs_service.stop_job)
