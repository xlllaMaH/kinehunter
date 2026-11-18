"""Жизненный цикл задания: статус меняется только здесь и только по таблице переходов (6.01).

Сервис работает в транзакции вызывающего кода и сам ничего не коммитит. Строка задания
блокируется (`FOR UPDATE`), поэтому два одновременных запроса (например, `pause` и `stop`)
выполняются по очереди, и второй видит уже новый статус.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from shared.protocol import MAX_THREADS
from shared.statuses import ChunkStatus, ItemStatus, JobStatus
from sqlalchemy import delete, func, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Event, Item, Job, JobWorker, RangeChunk, Worker
from coordinator.db.repo import chunks, events
from coordinator.db.repo.jobs import progress_for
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


class JobConflictError(RuntimeError):
    """Действие не подходит заданию в его нынешнем статусе (409)."""


# Удалять можно только то, над чем сейчас никто не работает
_DELETABLE = frozenset(
    {JobStatus.CREATED, JobStatus.STOPPED, JobStatus.COMPLETED, JobStatus.FAILED}
)


async def ensure_deletable(session: AsyncSession, job_id: int) -> None:
    """Проверяет, что задание есть и неактивно (блокирует его строку до конца транзакции)."""
    job = await get_for_update(session, job_id)
    if job.status not in _DELETABLE:
        raise JobConflictError(f"job {job_id} is {job.status.value}: stop it before deleting")


async def delete_job(session: AsyncSession, job_id: int) -> None:
    """Удаляет неактивное задание вместе с блоками, результатами, загрузками и событиями.

    Идущее, поставленное на паузу и останавливающееся задание удалить нельзя (`JobConflictError`):
    сначала его нужно остановить. Файлы на томах агентов не трогаются, координатор до них не
    достаёт. Запись о самом удалении остаётся в журнале аудита (его пишет middleware).
    """
    await ensure_deletable(session, job_id)
    # события при удалении задания сохраняют строки с пустым job_id; они стали бы мусором
    await session.execute(delete(Event).where(Event.job_id == job_id))
    # блоки, результаты, загрузки и привязки агентов уходят каскадом на уровне базы
    await session.execute(delete(Job).where(Job.id == job_id))
    await session.flush()
    session.expire_all()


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


async def start_job(session: AsyncSession, job_id: int, *, user_id: int | None = None) -> Job:
    """Запускает созданное задание: created -> validating -> running. У running ничего не делает."""
    job = await get_for_update(session, job_id)
    if job.status is JobStatus.RUNNING:
        return job
    if job.status is not JobStatus.CREATED:
        raise JobConflictError(f"job is {job.status.value}, only a created job can be started")
    await transition(session, job_id, JobStatus.VALIDATING, user_id=user_id)
    return await transition(session, job_id, JobStatus.RUNNING, user_id=user_id)


async def resume_job(session: AsyncSession, job_id: int, *, user_id: int | None = None) -> Job:
    """Возобновляет приостановленное или остановленное задание, блоки идут с сохранённого next_id.

    Из completed и failed вернуться нельзя: это решает таблица переходов (`InvalidTransitionError`).
    """
    return await transition(session, job_id, JobStatus.RUNNING, user_id=user_id)


async def pause_job(session: AsyncSession, job_id: int, *, user_id: int | None = None) -> Job:
    """Мягкая пауза: новые блоки не выдаются, идущие блоки агенты дорабатывают.

    running -> pausing, а когда ни одного блока в аренде не осталось, pausing -> paused (здесь же,
    если блоков в аренде уже нет, иначе это сделает фоновый `settle_jobs`). Повтор паузы ничего не
    меняет.
    """
    job = await get_for_update(session, job_id)
    if job.status in (JobStatus.PAUSING, JobStatus.PAUSED):
        return job
    await transition(session, job_id, JobStatus.PAUSING, user_id=user_id)
    return await settle_job(session, job_id)


async def stop_job(
    session: AsyncSession, job_id: int, *, user_id: int | None = None, reason: str | None = None
) -> Job:
    """Жёсткая остановка: агентам уходит cancel в ответе на heartbeat, они бросают блоки.

    running / pausing / paused -> stopping, а когда блоков в аренде не осталось, stopping ->
    stopped. Блок, брошенный по cancel, возвращается в очередь с сохранённым `next_id` и без траты
    попытки, поэтому `resume` продолжит с того же места. Не начатое задание (created, validating)
    становится stopped сразу. Повтор остановки ничего не меняет.
    """
    job = await get_for_update(session, job_id)
    if job.status in (JobStatus.STOPPING, JobStatus.STOPPED):
        return job
    if job.status in (JobStatus.CREATED, JobStatus.VALIDATING):
        return await transition(session, job_id, JobStatus.STOPPED, user_id=user_id, reason=reason)
    await transition(session, job_id, JobStatus.STOPPING, user_id=user_id, reason=reason)
    return await settle_job(session, job_id)


async def _has_leased_chunks(session: AsyncSession, job_id: int) -> bool:
    return (
        await session.scalar(
            select(RangeChunk.id)
            .where(RangeChunk.job_id == job_id, RangeChunk.status == ChunkStatus.LEASED)
            .limit(1)
        )
    ) is not None


# Промежуточный статус -> куда задание переходит, когда агенты вернули все блоки
_SETTLES_TO = {JobStatus.PAUSING: JobStatus.PAUSED, JobStatus.STOPPING: JobStatus.STOPPED}


async def settle_job(session: AsyncSession, job_id: int) -> Job:
    """pausing -> paused и stopping -> stopped, если у задания не осталось блоков в аренде."""
    job = await get_for_update(session, job_id)
    target = _SETTLES_TO.get(job.status)
    if target is None or await _has_leased_chunks(session, job_id):
        return job
    return await transition(session, job_id, target, reason="all chunks returned")


async def settle_jobs(session: AsyncSession) -> list[int]:
    """Доводит все промежуточные задания до paused / stopped (фоновый проход)."""
    ids = list(
        await session.scalars(
            select(Job.id).where(Job.status.in_(list(_SETTLES_TO))).order_by(Job.id)
        )
    )
    settled = []
    for job_id in ids:
        before = (await get_for_update(session, job_id)).status
        job = await settle_job(session, job_id)
        if job.status is not before:
            settled.append(job_id)
    return settled


# Элементы, по которым работа ещё идёт: пока они есть, задание не закончено
_UNFINISHED_ITEMS = (
    ItemStatus.PENDING,
    ItemStatus.CHECKING,
    ItemStatus.RETRY_WAIT,
    ItemStatus.RATE_LIMITED,
    ItemStatus.FOUND,
    ItemStatus.DOWNLOAD_QUEUED,
    ItemStatus.DOWNLOADING,
)


async def _finished_outcome(session: AsyncSession, job: Job) -> JobStatus | None:
    """Конечное задание закончено, когда весь диапазон нарезан, все блоки закрыты и по всем
    элементам работа завершена. Есть блоки failed значит `failed`, иначе `completed`."""
    if job.range_end is None:
        return None
    open_chunks = await session.scalar(
        select(func.count()).where(
            RangeChunk.job_id == job.id,
            RangeChunk.status.in_((ChunkStatus.PENDING, ChunkStatus.LEASED)),
        )
    )
    if open_chunks:
        return None
    last_end = await session.scalar(
        select(func.max(RangeChunk.end)).where(RangeChunk.job_id == job.id)
    )
    if last_end is None or last_end < job.range_end:
        return None  # остаток диапазона ещё не нарезан (producer)
    unfinished = await session.scalar(
        select(Item.id).where(Item.job_id == job.id, Item.status.in_(_UNFINISHED_ITEMS)).limit(1)
    )
    if unfinished is not None:
        return None
    failed = await session.scalar(
        select(RangeChunk.id)
        .where(RangeChunk.job_id == job.id, RangeChunk.status == ChunkStatus.FAILED)
        .limit(1)
    )
    return JobStatus.FAILED if failed is not None else JobStatus.COMPLETED


async def _missing_in_a_row(session: AsyncSession, job: Job, wanted: int) -> bool:
    """Последние `wanted` обработанных id подряд оказались not_found.

    «Обработанные» это id ниже границы: наименьшего `next_id` среди незакрытых блоков. Агенты
    идут по блокам параллельно, поэтому за границей id могут быть пропущены.
    """
    frontier = await session.scalar(
        select(func.min(RangeChunk.next_id)).where(
            RangeChunk.job_id == job.id, RangeChunk.status != ChunkStatus.DONE
        )
    )
    if frontier is None:  # все блоки закрыты
        last_end = await session.scalar(
            select(func.max(RangeChunk.end)).where(RangeChunk.job_id == job.id)
        )
        frontier = job.range_start if last_end is None else last_end + 1
    rows = (
        await session.execute(
            select(Item.external_id, Item.status)
            .where(Item.job_id == job.id, Item.external_id < frontier)
            .order_by(Item.external_id.desc())
            .limit(wanted)
        )
    ).all()
    return (
        len(rows) == wanted
        and all(status is ItemStatus.NOT_FOUND for _, status in rows)
        and rows[0].external_id - rows[-1].external_id == wanted - 1
    )


async def _stop_reason(session: AsyncSession, job: Job) -> str | None:
    """Какое стоп-условие задания сработало (None: ни одно). По умолчанию все выключены."""
    limits = JobLimits.from_json(job.limits)
    if (
        limits.max_runtime_s is not None
        and job.started_at is not None
        and (datetime.now(UTC) - job.started_at).total_seconds() >= limits.max_runtime_s
    ):
        return f"time limit {limits.max_runtime_s} s reached"
    if limits.max_ids is not None:
        done = (await progress_for(session, [job.id]))[job.id].ids_processed
        if done >= limits.max_ids:
            return f"id limit {limits.max_ids} reached"
    if limits.max_missing_in_a_row is not None and await _missing_in_a_row(
        session, job, limits.max_missing_in_a_row
    ):
        return f"{limits.max_missing_in_a_row} missing ids in a row"
    return None


async def evaluate_running_jobs(session: AsyncSession) -> list[tuple[int, JobStatus]]:
    """Автозавершение и стоп-условия выполняющихся заданий (фоновый проход).

    Закончившееся конечное задание становится `completed` (или `failed`, если есть упавшие
    блоки). Сработавшее стоп-условие останавливает задание обычным `stop`: его можно возобновить,
    сняв или подняв лимит. Возвращает (id, новый статус) тех, кто сменил статус.
    """
    ids = list(
        await session.scalars(
            select(Job.id).where(Job.status == JobStatus.RUNNING).order_by(Job.id)
        )
    )
    changed: list[tuple[int, JobStatus]] = []
    for job_id in ids:
        job = await get_for_update(session, job_id)
        if job.status is not JobStatus.RUNNING:
            continue
        outcome = await _finished_outcome(session, job)
        if outcome is not None:
            reason = "all chunks done" if outcome is JobStatus.COMPLETED else "some chunks failed"
            await transition(session, job_id, outcome, reason=reason)
            changed.append((job_id, outcome))
            continue
        why = await _stop_reason(session, job)
        if why is not None:
            stopped = await stop_job(session, job_id, reason=why)
            changed.append((job_id, stopped.status))
    return changed


# Повтор можно просить, пока задание живо: у завершённого блоки уже никто не возьмёт
_RETRYABLE_JOBS = frozenset(
    {JobStatus.CREATED, JobStatus.RUNNING, JobStatus.PAUSING, JobStatus.PAUSED, JobStatus.STOPPED}
)
_RETRY_STATUSES = (ItemStatus.FAILED, ItemStatus.CANCELLED)
# Сколько ошибочных id повторяем за один запрос (остальные при следующем)
MAX_RETRY_ITEMS = 100_000


@dataclass(frozen=True)
class RetryResult:
    items_reset: int  # элементов вернулось в pending
    chunks_created: int  # новых блоков под ошибочные id
    chunks_reset: int  # упавших блоков вернулось в очередь
    skipped: int  # id, для которых блок создать не удалось


async def _failed_runs(session: AsyncSession, job_id: int) -> list[tuple[int, int]]:
    """Ошибочные id подряд, как отрезки [a, b] (ограничено `MAX_RETRY_ITEMS` id)."""
    rows = await session.execute(
        text(
            "SELECT min(external_id), max(external_id) FROM ("
            "  SELECT external_id, external_id - row_number() OVER (ORDER BY external_id) AS grp"
            "  FROM (SELECT external_id FROM items WHERE job_id = :j AND status = ANY(:st)"
            "        ORDER BY external_id LIMIT :lim) AS failed"
            ") AS islands GROUP BY grp ORDER BY 1"
        ),
        {"j": job_id, "st": [x.value for x in _RETRY_STATUSES], "lim": MAX_RETRY_ITEMS},
    )
    return [(int(a), int(b)) for a, b in rows]


def _split(runs: list[tuple[int, int]], size: int) -> list[tuple[int, int]]:
    out = []
    for a, b in runs:
        while a <= b:
            end = min(b, a + size - 1)
            out.append((a, end))
            a = end + 1
    return out


async def retry_failed(
    session: AsyncSession, job_id: int, *, user_id: int | None = None
) -> RetryResult:
    """Повторяет ошибочные (failed, cancelled) элементы задания.

    Упавшие блоки возвращаются в очередь, а для остальных ошибочных id создаются небольшие блоки
    (они могут перекрывать закрытые блоки: закрытый блок уже не откроешь). Элементы становятся
    pending и проверяются заново. Завершённому заданию повтор недоступен (`JobConflictError`):
    его блоки уже никто не выдаёт.
    """
    job = await get_for_update(session, job_id)
    if job.status not in _RETRYABLE_JOBS:
        raise JobConflictError(
            f"job is {job.status.value}, failed items can only be retried while the job is "
            "not finished"
        )
    # 1. упавшие блоки: обратно в очередь с чистыми попытками, их элементы тоже
    reset_chunks = (
        await session.execute(
            update(RangeChunk)
            .where(RangeChunk.job_id == job_id, RangeChunk.status == ChunkStatus.FAILED)
            .values(status=ChunkStatus.PENDING, attempt=0, leased_by=None, lease_expires_at=None)
            .returning(RangeChunk.start, RangeChunk.end)
            .execution_options(synchronize_session=False)
        )
    ).all()
    items_reset = 0
    for start, end in reset_chunks:
        res = await session.execute(
            update(Item)
            .where(
                Item.job_id == job_id,
                Item.external_id.between(start, end),
                Item.status.in_(_RETRY_STATUSES),
            )
            .values(status=ItemStatus.PENDING, attempts=0, error=None)
            .execution_options(synchronize_session=False)
        )
        items_reset += res.rowcount or 0  # type: ignore[attr-defined]

    # 2. остальные ошибочные id: новые блоки по chunk_size
    specs = _split(await _failed_runs(session, job_id), job.chunk_size)
    created = skipped = 0
    for batch_start in range(0, len(specs), 1000):
        batch = specs[batch_start : batch_start + 1000]
        taken = set(
            (r.start, r.end)
            for r in await session.execute(
                select(RangeChunk.start, RangeChunk.end).where(
                    RangeChunk.job_id == job_id,
                    tuple_(RangeChunk.start, RangeChunk.end).in_(batch),
                )
            )
        )
        for a, b in batch:
            pieces = [(a, b)]
            if (a, b) in taken:
                # такой блок уже есть (и он закрыт): режем пополам, чтобы границы отличались
                if a == b:
                    skipped += 1
                    continue
                mid = (a + b) // 2
                pieces = [(a, mid), (mid + 1, b)]
            for pa, pb in pieces:
                inserted = await chunks.create_unchecked(session, job_id, pa, pb)
                created += inserted
                skipped += 0 if inserted else pb - pa + 1
                if inserted:
                    res = await session.execute(
                        update(Item)
                        .where(
                            Item.job_id == job_id,
                            Item.external_id.between(pa, pb),
                            Item.status.in_(_RETRY_STATUSES),
                        )
                        .values(status=ItemStatus.PENDING, attempts=0, error=None)
                        .execution_options(synchronize_session=False)
                    )
                    items_reset += res.rowcount or 0  # type: ignore[attr-defined]
    if items_reset or created or reset_chunks:
        await events.record(
            session,
            operation="job.retry_failed",
            result=OperationResult.SUCCESS,
            job_id=job_id,
            message=f"{items_reset} items, {created} new chunks, {len(reset_chunks)} chunks reset",
            details={"user_id": user_id, "skipped": skipped},
        )
    return RetryResult(items_reset, created, len(reset_chunks), skipped)


class WorkerNotAssignedError(LookupError):
    """Агента нет в списке агентов задания (404)."""


async def assign_worker(
    session: AsyncSession,
    job_id: int,
    worker_id: int,
    *,
    threads: int | None = None,
    user_id: int | None = None,
) -> JobWorker:
    """Подключает агента к заданию или меняет его потоки в этом задании.

    Пока у задания нет ни одного подключённого агента, блоки берут все. Первый подключённый агент
    делает задание закрытым: дальше блоки получают только подключённые.
    """
    job = await get_for_update(session, job_id)
    if job.status in _LOCKED:
        raise JobConflictError(f"job is {job.status.value}, its workers cannot be changed")
    if threads is not None and not 1 <= threads <= MAX_THREADS:
        raise JobValidationError(f"threads must be between 1 and {MAX_THREADS}")
    if await session.get(Worker, worker_id) is None:
        raise JobValidationError(f"unknown workers: [{worker_id}]")
    link = await session.scalar(
        select(JobWorker).where(JobWorker.job_id == job_id, JobWorker.worker_id == worker_id)
    )
    if link is None:
        link = JobWorker(job_id=job_id, worker_id=worker_id, threads=threads)
        session.add(link)
    else:
        link.threads = threads
    await session.flush()
    await events.record(
        session,
        operation="job.worker_assigned",
        result=OperationResult.SUCCESS,
        job_id=job_id,
        worker_id=worker_id,
        details={"threads": threads, "user_id": user_id},
    )
    return link


async def unassign_worker(
    session: AsyncSession, job_id: int, worker_id: int, *, user_id: int | None = None
) -> None:
    """Снимает агента с задания. Его блок этого задания агент бросит по cancel в heartbeat.

    Последнего агента снять нельзя: пустой список означает «открыто всем», и задание
    неожиданно ушло бы всем агентам. Чтобы открыть задание всем, остановите его и создайте заново.
    """
    job = await get_for_update(session, job_id)
    if job.status in _LOCKED:
        raise JobConflictError(f"job is {job.status.value}, its workers cannot be changed")
    links = list(await session.scalars(select(JobWorker).where(JobWorker.job_id == job_id)))
    link = next((x for x in links if x.worker_id == worker_id), None)
    if link is None:
        raise WorkerNotAssignedError(f"worker {worker_id} is not assigned to job {job_id}")
    if len(links) == 1:
        raise JobConflictError(
            "this is the last worker of the job: removing it would open the job to all workers"
        )
    await session.delete(link)
    await session.flush()
    await events.record(
        session,
        operation="job.worker_removed",
        result=OperationResult.SUCCESS,
        job_id=job_id,
        worker_id=worker_id,
        details={"user_id": user_id},
    )


# У этих заданий лимиты уже не имеют смысла
_LOCKED = frozenset({JobStatus.COMPLETED, JobStatus.FAILED})


async def update_job(
    session: AsyncSession,
    job_id: int,
    *,
    name: str | None = None,
    limits_patch: dict[str, Any] | None = None,
    user_id: int | None = None,
) -> Job:
    """Меняет название и лимиты на ходу. Лимиты сливаются с прежними.

    В `limits_patch` попадают только присланные поля: отсутствующее остаётся как было, `None`
    снимает ограничение. Итог проверяет `JobLimits`. Агенты узнают новые значения из ответа на
    ближайший heartbeat. Завершённое и упавшее задание менять нельзя.
    """
    job = await get_for_update(session, job_id)
    if job.status in _LOCKED:
        raise JobConflictError(f"job is {job.status.value}, its settings cannot be changed")
    changes: dict[str, Any] = {}
    if name is not None:
        name = name.strip()
        if not name:
            raise JobValidationError("name must not be empty")
        changes["name"] = name
        job.name = name
    if limits_patch:
        merged = {**job.limits, **limits_patch}
        try:
            limits = JobLimits.model_validate({k: v for k, v in merged.items() if v is not None})
        except ValueError as exc:
            raise JobValidationError(str(exc)) from exc
        job.limits = limits.to_json()
        changes["limits"] = job.limits
    if changes:
        await session.flush()
        await events.record(
            session,
            operation="job.updated",
            result=OperationResult.SUCCESS,
            job_id=job.id,
            details={**changes, "user_id": user_id},
        )
    return job


async def worker_settings(session: AsyncSession, worker: Worker) -> tuple[int, float | None]:
    """Потоки агента и потолок общего RPS с учётом задания, которое он сейчас выполняет.

    Потоки: индивидуальные для задания (`job_workers.threads`), затем общие `limits.threads`,
    затем собственные потоки агента. Потолок RPS это `limits.rps` задания или None.
    """
    row = (
        await session.execute(
            select(Job.limits, JobWorker.threads)
            .select_from(RangeChunk)
            .join(Job, Job.id == RangeChunk.job_id)
            .outerjoin(JobWorker, (JobWorker.job_id == Job.id) & (JobWorker.worker_id == worker.id))
            .where(RangeChunk.leased_by == worker.id, RangeChunk.status == ChunkStatus.LEASED)
            .order_by(Job.id)
            .limit(1)
        )
    ).first()
    if row is None:
        return worker.threads, None
    limits = JobLimits.from_json(row.limits)
    return row.threads or limits.threads or worker.threads, limits.rps


__all__ = [
    "WorkerNotAssignedError",
    "assign_worker",
    "unassign_worker",
    "MAX_RETRY_ITEMS",
    "RetryResult",
    "retry_failed",
    "evaluate_running_jobs",
    "stop_job",
    "pause_job",
    "settle_job",
    "settle_jobs",
    "resume_job",
    "start_job",
    "JobConflictError",
    "worker_settings",
    "update_job",
    "InvalidTransitionError",
    "JobNotFoundError",
    "JobValidationError",
    "WorkerAssignment",
    "create_job",
    "get_for_update",
    "transition",
]
