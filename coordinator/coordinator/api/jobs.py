"""API заданий для фронта: создание, карточка и управление (этап 6)."""

import csv
import io
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from shared.statuses import ItemStatus, JobStatus
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.api.deps import RequireAdmin, RequireOperator, RequireViewer, SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.schemas import (
    EventOut,
    EventPage,
    ItemOut,
    ItemPage,
    JobCreateRequest,
    JobDetail,
    JobPage,
    JobPatchRequest,
    JobProgress,
    JobWorkerOut,
    JobWorkerRequest,
    RetryOut,
)
from coordinator.db.models import Job, JobWorker
from coordinator.db.repo import events as events_repo
from coordinator.db.repo import jobs as jobs_repo
from coordinator.db.repo import media as media_repo
from coordinator.domain.enums import EventLevel, OperationResult
from coordinator.domain.limits import JobLimits
from coordinator.domain.ranges import IdRange, RangeError
from coordinator.domain.states import InvalidTransitionError
from coordinator.services import jobs as jobs_service
from coordinator.services import storage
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


@router.post(
    "",
    dependencies=[RequireOperator],
    response_model=JobDetail,
    status_code=status.HTTP_201_CREATED,
)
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


@router.get("", dependencies=[RequireViewer], response_model=JobPage)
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


@router.get("/{job_id}", dependencies=[RequireViewer], response_model=JobDetail)
async def get_job(job_id: int, session: SessionDep) -> JobDetail:
    job = await session.get(Job, job_id)
    if job is None:
        raise ApiError(404, "job_not_found", f"job {job_id} not found")
    return await job_detail(session, job)


@router.patch("/{job_id}", dependencies=[RequireOperator], response_model=JobDetail)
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


@router.delete("/{job_id}", dependencies=[RequireAdmin], status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(
    job_id: int,
    request: Request,
    response: Response,
    session: SessionDep,
    purge_videos: Annotated[
        bool, Query(description="удалить и видео задания из хранилища и каталога")
    ] = False,
) -> None:
    """Удаляет неактивное задание со всеми его записями (только admin). Идущее, на паузе и
    останавливающееся нельзя: сначала остановите.

    Без `purge_videos` скачанные видео остаются в «Загрузках» (каталог от заданий не зависит).
    С `purge_videos=true` сначала удаляются видео задания из хранилища (число в заголовке
    `X-Videos-Deleted`), и только потом само задание: если хранилище не ответило, не удаляется
    ничего. Копии на агентах стираются самими агентами после заливки (`DELETE_LOCAL_AFTER_UPLOAD`).
    """
    try:
        await jobs_service.ensure_deletable(session, job_id)
        if purge_videos:
            deleted = await _purge_videos(request, session, job_id)
            response.headers["X-Videos-Deleted"] = str(deleted)
            request.state.audit_details = {"purge_videos": True, "videos_deleted": deleted}
        await jobs_service.delete_job(session, job_id)
    except jobs_service.JobNotFoundError as exc:
        raise ApiError(404, "job_not_found", str(exc)) from exc
    except jobs_service.JobConflictError as exc:
        raise ApiError(409, "job_not_deletable", str(exc)) from exc


async def _purge_videos(request: Request, session: AsyncSession, job_id: int) -> int:
    """Удаляет из хранилища и каталога видео задания. Возвращает, сколько видео удалено."""
    cfg = request.app.state.settings.s3_admin
    if cfg is None:
        raise ApiError(503, "storage_disabled", "the video storage is not configured for deletion")
    rows = await media_repo.stored_for_job(session, job_id)
    keys = [k for r in rows for k in storage.video_keys(r.external_id, r.s3_key, r.thumb_key)]
    try:
        await storage.delete_objects(cfg, keys)
    except storage.StorageError as exc:
        raise ApiError(502, "storage_error", str(exc)) from exc
    ids = [r.external_id for r in rows]
    await media_repo.forget(session, ids)
    await media_repo.forget_files(session, ids)
    return len(ids)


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


@router.post("/{job_id}/start", dependencies=[RequireOperator], response_model=JobDetail)
async def start_job(job_id: int, session: SessionDep) -> JobDetail:
    """Запускает созданное задание: оно становится running, агенты начинают брать блоки."""
    return await _run_action(session, job_id, jobs_service.start_job)


@router.post("/{job_id}/resume", dependencies=[RequireOperator], response_model=JobDetail)
async def resume_job(job_id: int, session: SessionDep) -> JobDetail:
    """Возобновляет приостановленное или остановленное задание с сохранённого места."""
    return await _run_action(session, job_id, jobs_service.resume_job)


@router.post("/{job_id}/pause", dependencies=[RequireOperator], response_model=JobDetail)
async def pause_job(job_id: int, session: SessionDep) -> JobDetail:
    """Мягкая пауза: новые блоки не выдаются, идущие агенты дорабатывают."""
    return await _run_action(session, job_id, jobs_service.pause_job)


@router.post("/{job_id}/stop", dependencies=[RequireOperator], response_model=JobDetail)
async def stop_job(job_id: int, session: SessionDep) -> JobDetail:
    """Жёсткая остановка: агенты бросают блоки по команде cancel, место сохраняется (next_id)."""
    return await _run_action(session, job_id, jobs_service.stop_job)


CSV_PAGE = 1000
# Таблицы открывают текст, начинающийся с этих знаков, как формулу: защищаемся от CSV-инъекции
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value: object) -> object:
    if isinstance(value, ItemStatus):
        return value.value
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return "" if value is None else value


def _csv_line(values: Sequence[object]) -> str:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="\r\n").writerow(values)
    return buffer.getvalue()


async def _csv_stream(
    request: Request, job_id: int, flt: jobs_repo.ItemFilter
) -> AsyncIterator[str]:
    # своя сессия: зависимость сессии закрылась бы раньше, чем уйдёт тело потока
    yield _csv_line(jobs_repo.ITEM_COLUMNS)
    after: int | None = None
    while True:
        async with request.app.state.session_factory() as session:
            rows = await jobs_repo.items_after(session, job_id, flt, after=after, limit=CSV_PAGE)
        for row in rows:
            yield _csv_line([_csv_cell(row[c]) for c in jobs_repo.ITEM_COLUMNS])
        if len(rows) < CSV_PAGE:
            return
        after = int(rows[-1]["external_id"])  # type: ignore[call-overload]


@router.get("/{job_id}/items", dependencies=[RequireViewer], response_model=ItemPage)
async def list_items(
    job_id: int,
    request: Request,
    session: SessionDep,
    statuses: Annotated[list[ItemStatus] | None, Query(alias="status")] = None,
    id_from: Annotated[int | None, Query(ge=0)] = None,
    id_to: Annotated[int | None, Query(ge=0)] = None,
    title: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    fmt: Annotated[str, Query(alias="format", pattern="^(json|csv)$")] = "json",
) -> ItemPage | StreamingResponse:
    """Результаты по id: фильтры по статусу (можно несколько), диапазону id и названию.

    `format=csv` отдаёт все подходящие строки файлом (постраничный вывод не действует).
    """
    if await session.get(Job, job_id) is None:
        raise ApiError(404, "job_not_found", f"job {job_id} not found")
    flt = jobs_repo.ItemFilter(tuple(statuses or ()), id_from, id_to, title)
    if fmt == "csv":
        return StreamingResponse(
            _csv_stream(request, job_id, flt),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="job-{job_id}-items.csv"'},
        )
    rows = await jobs_repo.list_items(session, job_id, flt, limit=limit, offset=offset)
    return ItemPage(
        items=[ItemOut(**r) for r in rows],  # type: ignore[arg-type]
        total=await jobs_repo.count_items(session, job_id, flt),
        limit=limit,
        offset=offset,
    )


@router.post("/{job_id}/items/retry", dependencies=[RequireOperator], response_model=RetryOut)
async def retry_failed_items(job_id: int, session: SessionDep) -> RetryOut:
    """Повторяет ошибочные элементы: они проверяются заново (недоступно завершённому заданию)."""
    try:
        result = await jobs_service.retry_failed(session, job_id)
    except jobs_service.JobNotFoundError as exc:
        raise ApiError(404, "job_not_found", str(exc)) from exc
    except jobs_service.JobConflictError as exc:
        raise _conflict(exc) from exc
    return RetryOut(
        items_reset=result.items_reset,
        chunks_created=result.chunks_created,
        chunks_reset=result.chunks_reset,
        skipped=result.skipped,
    )


@router.get("/{job_id}/events", dependencies=[RequireViewer], response_model=EventPage)
async def list_events(
    job_id: int,
    session: SessionDep,
    levels: Annotated[list[EventLevel] | None, Query(alias="level")] = None,
    results: Annotated[list[OperationResult] | None, Query(alias="result")] = None,
    operation: Annotated[str | None, Query(max_length=64)] = None,
    worker_id: Annotated[int | None, Query(gt=0)] = None,
    chunk_id: Annotated[int | None, Query(gt=0)] = None,
    external_id: Annotated[int | None, Query(ge=0)] = None,
    ts_from: datetime | None = None,
    ts_to: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> EventPage:
    """Журнал задания от новых событий к старым: фильтры по уровню, результату, операции,
    агенту, блоку, id и времени."""
    if await session.get(Job, job_id) is None:
        raise ApiError(404, "job_not_found", f"job {job_id} not found")
    flt = events_repo.EventFilter(
        tuple(levels or ()),
        tuple(results or ()),
        operation,
        worker_id,
        chunk_id,
        external_id,
        ts_from,
        ts_to,
    )
    rows, total = await events_repo.list_for_job(session, job_id, flt, limit=limit, offset=offset)
    return EventPage(
        items=[EventOut.model_validate(e, from_attributes=True) for e in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/{job_id}/workers/{worker_id}", dependencies=[RequireOperator], response_model=JobDetail
)
async def assign_worker(
    job_id: int, worker_id: int, session: SessionDep, body: JobWorkerRequest | None = None
) -> JobDetail:
    """Подключает агента к заданию на ходу (или меняет его потоки в задании).

    Пока агентов не подключено, блоки берут все; с первым подключённым задание становится
    закрытым: блоки получают только подключённые агенты.
    """
    try:
        await jobs_service.assign_worker(
            session, job_id, worker_id, threads=None if body is None else body.threads
        )
        job = await jobs_service.get_for_update(session, job_id)
    except jobs_service.JobNotFoundError as exc:
        raise ApiError(404, "job_not_found", str(exc)) from exc
    except JobValidationError as exc:
        raise ApiError(422, "invalid_job", str(exc)) from exc
    except jobs_service.JobConflictError as exc:
        raise _conflict(exc) from exc
    return await job_detail(session, job)


@router.delete(
    "/{job_id}/workers/{worker_id}", dependencies=[RequireOperator], response_model=JobDetail
)
async def unassign_worker(job_id: int, worker_id: int, session: SessionDep) -> JobDetail:
    """Снимает агента с задания на ходу: его блок этого задания он бросит по команде cancel."""
    try:
        job = await jobs_service.get_for_update(session, job_id)
        await jobs_service.unassign_worker(session, job_id, worker_id)
    except (jobs_service.JobNotFoundError, jobs_service.WorkerNotAssignedError) as exc:
        raise ApiError(404, "not_found", str(exc)) from exc
    except jobs_service.JobConflictError as exc:
        raise _conflict(exc) from exc
    return await job_detail(session, job)
