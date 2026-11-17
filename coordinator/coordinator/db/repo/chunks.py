"""Блоки диапазона: создание пачки и выдача блока агенту. Коммитит вызывающий код."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum

from shared.statuses import ChunkStatus, JobStatus, WorkerStatus
from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Job, JobWorker, RangeChunk, Worker
from coordinator.domain.chunking import ChunkSpec

# asyncpg принимает не больше 32767 параметров в запросе; на блок идёт 4 параметра
_INSERT_BATCH = 5000

# Три пропущенных heartbeat (по 5 с) и запас: заминка не отнимает блок, падение видно за полминуты
DEFAULT_LEASE_SECONDS = 30


class JobNotFoundError(LookupError):
    """Задания с таким id нет."""


class WorkerNotFoundError(LookupError):
    """Агента с таким id нет."""


class ChunkOverlapError(ValueError):
    """Новые блоки перекрывают друг друга или уже созданные блоки задания.

    Одни и те же id нельзя отдать в двух блоках: их проверили бы дважды.
    """


def _check_no_overlaps(specs: list[ChunkSpec], existing: list[tuple[int, int]]) -> None:
    for left, right in zip(specs, specs[1:], strict=False):
        if right.start <= left.end:
            raise ChunkOverlapError(
                f"chunks [{left.start},{left.end}] and [{right.start},{right.end}] overlap"
            )
    known = set(existing)
    for spec in specs:
        if (spec.start, spec.end) in known:
            continue  # точный дубль, он будет пропущен, а не создан второй раз
        for start, end in existing:
            if start <= spec.end and spec.start <= end:
                raise ChunkOverlapError(
                    f"chunk [{spec.start},{spec.end}] overlaps the existing chunk [{start},{end}]"
                )


async def create_many(session: AsyncSession, job_id: int, specs: Sequence[ChunkSpec]) -> int:
    """Создаёт блоки задания в статусе pending и возвращает, сколько добавлено.

    Блоки, которые уже есть (те же `start` и `end`), пропускаются без ошибки: повторный вызов
    после сбоя создаёт только недостающие. Блок с другими границами, но общими id, это
    `ChunkOverlapError`, и тогда ничего не записывается. Вызовы для одного задания
    выстраиваются в очередь блокировкой строки задания.
    """
    if not specs:
        return 0
    job = (
        await session.execute(
            select(Job.range_start, Job.range_end)
            .where(Job.id == job_id)
            .with_for_update(key_share=True)  # FOR NO KEY UPDATE: вставка блоков не блокируется
        )
    ).one_or_none()
    if job is None:
        raise JobNotFoundError(f"job {job_id} does not exist")

    ordered = sorted(specs, key=lambda s: s.start)
    low, high = ordered[0].start, max(s.end for s in ordered)
    if low < job.range_start or (job.range_end is not None and high > job.range_end):
        raise ValueError(
            f"chunks [{low},{high}] lie outside of the job range "
            f"[{job.range_start},{'' if job.range_end is None else job.range_end}]"
        )

    existing = [
        (start, end)
        for start, end in (
            await session.execute(
                select(RangeChunk.start, RangeChunk.end).where(
                    RangeChunk.job_id == job_id, RangeChunk.start <= high, RangeChunk.end >= low
                )
            )
        ).all()
    ]
    _check_no_overlaps(ordered, existing)

    created = 0
    for offset in range(0, len(ordered), _INSERT_BATCH):
        batch = ordered[offset : offset + _INSERT_BATCH]
        stmt = (
            insert(RangeChunk)
            .values(
                [
                    {"job_id": job_id, "start": s.start, "end": s.end, "next_id": s.start}
                    for s in batch
                ]
            )
            .on_conflict_do_nothing(constraint="uq_range_chunks_job_id_start_end")
            .returning(RangeChunk.id)
        )
        created += len((await session.execute(stmt)).all())
    return created


async def create_unchecked(session: AsyncSession, job_id: int, start: int, end: int) -> int:
    """Один блок без проверки перекрытия: повтор ошибочных id ложится поверх закрытых блоков.

    Возвращает 1, если блок создан, 0, если точно такой уже есть.
    """
    stmt = (
        insert(RangeChunk)
        .values(job_id=job_id, start=start, end=end, next_id=start)
        .on_conflict_do_nothing(constraint="uq_range_chunks_job_id_start_end")
        .returning(RangeChunk.id)
    )
    return len((await session.execute(stmt)).all())


def _job_is_open_to(worker_id: int):
    """Задание выполняется и либо открыто всем агентам, либо агент в его списке (job_workers)."""
    has_list = exists().where(JobWorker.job_id == Job.id)
    in_list = exists().where(JobWorker.job_id == Job.id, JobWorker.worker_id == worker_id)
    return and_(Job.status == JobStatus.RUNNING, or_(~has_list, in_list))


async def lease(
    session: AsyncSession,
    *,
    worker_id: int,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    min_free_bytes: int | None = None,
) -> RangeChunk | None:
    """Выдаёт агенту один блок в аренду или None, если выдавать нечего.

    Берётся блок выполняющегося задания, доступного этому агенту. Если агент уже держит блок
    (он перезапустился или повторил запрос), он получает его же и продолжает с сохранённого
    `next_id`. Иначе сначала чужой блок с истёкшей арендой (брошенный упавшим агентом, он всегда
    левее ещё не тронутых), затем свободный. Среди кандидатов побеждает меньший номер задания
    и меньший `start`. Блок захватывается через `FOR UPDATE SKIP LOCKED`: параллельный запрос
    не ждёт и не получает тот же блок, а берёт следующий. Новая выдача увеличивает `attempt`,
    возврат своего блока нет. Агент без права на блоки (disabled) ничего не получает. Не получает
    и агент, у которого по последнему heartbeat свободно меньше `min_free_bytes`: новые файлы ему
    некуда класть. Если место неизвестно (агент его не присылал), блок выдаётся.
    """
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    row = (
        await session.execute(select(Worker.status, Worker.disk_free).where(Worker.id == worker_id))
    ).one_or_none()
    if row is None:
        raise WorkerNotFoundError(f"worker {worker_id} does not exist")
    if row.status is WorkerStatus.DISABLED:
        return None
    if min_free_bytes is not None and row.disk_free is not None and row.disk_free < min_free_bytes:
        return None

    now = func.clock_timestamp()
    new_expiry = now + timedelta(seconds=lease_seconds)
    # (условие выбора, что записать). Сначала блок, который агент уже держит (перезапуск агента
    # или повтор запроса): ему возвращается тот же блок с сохранённого next_id, без новой попытки.
    # Дальше чужой блок с истёкшей арендой, затем свободный: оба это новая попытка.
    stages = (
        (
            and_(RangeChunk.status == ChunkStatus.LEASED, RangeChunk.leased_by == worker_id),
            {"lease_expires_at": func.greatest(RangeChunk.lease_expires_at, new_expiry)},
        ),
        (
            and_(RangeChunk.status == ChunkStatus.LEASED, RangeChunk.lease_expires_at < now),
            {
                "status": ChunkStatus.LEASED,
                "leased_by": worker_id,
                "lease_expires_at": new_expiry,
                "attempt": RangeChunk.attempt + 1,
            },
        ),
        (
            RangeChunk.status == ChunkStatus.PENDING,
            {
                "status": ChunkStatus.LEASED,
                "leased_by": worker_id,
                "lease_expires_at": new_expiry,
                "attempt": RangeChunk.attempt + 1,
            },
        ),
    )
    for condition, values in stages:
        picked = (
            select(RangeChunk.id)
            .join(Job, Job.id == RangeChunk.job_id)
            .where(_job_is_open_to(worker_id), condition)
            .order_by(RangeChunk.job_id, RangeChunk.start)
            .limit(1)
            .with_for_update(skip_locked=True, of=RangeChunk)
            .scalar_subquery()
        )
        stmt = (
            update(RangeChunk)
            .where(RangeChunk.id == picked)
            .values(**values)
            .returning(RangeChunk)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        chunk = (await session.execute(stmt)).scalar_one_or_none()
        if chunk is not None:
            return chunk
    return None


class NextIdOutOfRangeError(ValueError):
    """`next_id` лежит вне блока: допустимо от `start` до `end + 1` (блок пройден целиком)."""


async def renew(
    session: AsyncSession,
    *,
    chunk_id: int,
    worker_id: int,
    next_id: int | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> RangeChunk | None:
    """Продлевает аренду блока и, если передан, сохраняет `next_id`. Только для владельца.

    Возвращает блок или None, если он уже не принадлежит агенту (отдан другому, закончен,
    возвращён в очередь): так `progress` отвечает 409. Аренда, которая истекла, но блок ещё никто
    не взял, остаётся за агентом и продлевается: его работа не пропадает.
    `next_id` не двигается назад, поэтому запоздавший повтор старого `progress` безвреден.
    """
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    row = (
        await session.execute(
            select(RangeChunk.start, RangeChunk.end, RangeChunk.next_id)
            .where(
                RangeChunk.id == chunk_id,
                RangeChunk.status == ChunkStatus.LEASED,
                RangeChunk.leased_by == worker_id,
            )
            .with_for_update()  # перехват блока другим агентом подождёт или обойдёт эту строку
        )
    ).one_or_none()
    if row is None:
        return None
    if next_id is not None and not row.start <= next_id <= row.end + 1:
        raise NextIdOutOfRangeError(
            f"next_id {next_id} is outside of the chunk [{row.start},{row.end}]"
        )

    now = func.clock_timestamp()
    values = {
        "lease_expires_at": func.greatest(
            RangeChunk.lease_expires_at, now + timedelta(seconds=lease_seconds)
        )
    }
    if next_id is not None:
        values["next_id"] = func.greatest(RangeChunk.next_id, next_id)
    stmt = (
        update(RangeChunk)
        .where(RangeChunk.id == chunk_id)
        .values(**values)
        .returning(RangeChunk)
        .execution_options(populate_existing=True, synchronize_session=False)
    )
    return (await session.execute(stmt)).scalar_one()


async def extend_all(
    session: AsyncSession, *, worker_id: int, lease_seconds: int = DEFAULT_LEASE_SECONDS
) -> int:
    """Продлевает аренду всех блоков агента (heartbeat) и возвращает их число."""
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be positive")
    stmt = (
        update(RangeChunk)
        .where(RangeChunk.leased_by == worker_id, RangeChunk.status == ChunkStatus.LEASED)
        .values(
            lease_expires_at=func.greatest(
                RangeChunk.lease_expires_at,
                func.clock_timestamp() + timedelta(seconds=lease_seconds),
            )
        )
        .returning(RangeChunk.id)
        .execution_options(synchronize_session=False)
    )
    return len((await session.execute(stmt)).all())


# Жёсткая остановка: у таких заданий агенту нужно бросить блок (cancel в ответе на heartbeat)
_CANCELLING_JOBS = (JobStatus.STOPPING, JobStatus.STOPPED, JobStatus.FAILED)


async def has_blocks_to_cancel(session: AsyncSession, worker_id: int) -> bool:
    """У агента есть блок задания, которое останавливают или упало, или его с задания сняли."""
    # агент снят с задания, у которого есть список агентов: блок надо бросить
    has_list = exists().where(JobWorker.job_id == Job.id)
    in_list = exists().where(JobWorker.job_id == Job.id, JobWorker.worker_id == worker_id)
    found = await session.scalar(
        select(RangeChunk.id)
        .join(Job, Job.id == RangeChunk.job_id)
        .where(
            RangeChunk.leased_by == worker_id,
            RangeChunk.status == ChunkStatus.LEASED,
            or_(Job.status.in_(_CANCELLING_JOBS), and_(has_list, ~in_list)),
        )
        .limit(1)
    )
    return found is not None


class CloseOutcome(StrEnum):
    DONE = "done"  # блок закрыт как выполненный
    ALREADY_DONE = "already_done"  # повтор complete того же агента
    RETRY = "retry"  # fail: блок вернулся в очередь, его возьмёт другой агент
    FAILED = "failed"  # fail: попытки кончились, блок помечен failed
    NOT_OWNER = "not_owner"  # блок не принадлежит агенту (отдан другому, закрыт, неизвестен)
    INCOMPLETE = "incomplete"  # complete, но `next_id` не дошёл до конца блока


@dataclass(frozen=True)
class Closed:
    outcome: CloseOutcome
    chunk: RangeChunk | None = None


async def _own_chunk(session: AsyncSession, chunk_id: int) -> RangeChunk | None:
    return await session.scalar(
        select(RangeChunk)
        .where(RangeChunk.id == chunk_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def complete(session: AsyncSession, *, chunk_id: int, worker_id: int) -> Closed:
    """Закрывает блок как выполненный. Только владелец и только если пройден весь блок.

    Условие `next_id == end + 1` не даёт закрыть блок с дырой: если часть progress потерялась,
    агент получает INCOMPLETE и доотправляет недостающее. Повтор complete того же агента это
    ALREADY_DONE, а не ошибка (at-least-once).
    """
    chunk = await _own_chunk(session, chunk_id)
    if chunk is None:
        return Closed(CloseOutcome.NOT_OWNER)
    if chunk.status is ChunkStatus.DONE and chunk.leased_by == worker_id:
        return Closed(CloseOutcome.ALREADY_DONE, chunk)
    if chunk.status is not ChunkStatus.LEASED or chunk.leased_by != worker_id:
        return Closed(CloseOutcome.NOT_OWNER, chunk)
    if chunk.next_id != chunk.end + 1:
        return Closed(CloseOutcome.INCOMPLETE, chunk)
    chunk.status = ChunkStatus.DONE
    chunk.lease_expires_at = None  # leased_by остаётся: кто обработал блок
    await session.flush()
    return Closed(CloseOutcome.DONE, chunk)


async def fail(
    session: AsyncSession,
    *,
    chunk_id: int,
    worker_id: int,
    max_attempts: int,
    cancelled: bool = False,
) -> Closed:
    """Агент не смог обработать блок. Блок возвращается в очередь или, если попытки кончились,
    помечается failed (иначе блок, на котором падают все агенты, ходил бы по кругу вечно).

    При возврате в очередь `next_id` сохраняется: следующий агент продолжит с того же места.
    `cancelled`: агент бросил блок по команде координатора (задание останавливают). Это не сбой:
    блок всегда возвращается в очередь, а выданная попытка возвращается, чтобы остановки и
    возобновления задания не расходовали попытки и блок не становился failed.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    chunk = await _own_chunk(session, chunk_id)
    if chunk is None or chunk.status is not ChunkStatus.LEASED or chunk.leased_by != worker_id:
        return Closed(CloseOutcome.NOT_OWNER, chunk)
    if cancelled or chunk.attempt < max_attempts:
        chunk.status = ChunkStatus.PENDING
        chunk.leased_by = None
        chunk.lease_expires_at = None
        if cancelled:
            chunk.attempt = max(0, chunk.attempt - 1)
        outcome = CloseOutcome.RETRY
    else:
        chunk.status = ChunkStatus.FAILED
        chunk.lease_expires_at = None
        outcome = CloseOutcome.FAILED
    await session.flush()
    return Closed(outcome, chunk)


@dataclass(frozen=True)
class Reclaimed:
    """Блок, у которого истекла аренда: куда он ушёл и какие id в нём лежат."""

    chunk_id: int
    job_id: int
    start: int
    end: int
    worker_id: int | None  # кто держал блок
    failed: bool  # True: попытки кончились, блок стал failed, а не вернулся в очередь


async def reclaim_expired(session: AsyncSession, *, max_attempts: int) -> list[Reclaimed]:
    """Забирает блоки с истёкшей арендой у пропавших агентов (reaper).

    Блок возвращается в `pending` с сохранённым `next_id`: следующий агент продолжит с того же
    места. Блок, который уже выдавали `max_attempts` раз, становится `failed`: иначе блок, на
    котором падают все агенты, ходил бы по кругу вечно (так же, как после `fail`).
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    # Строки блокируются: продлевающий аренду агент (`renew`) держит свою блокировку, и такой
    # блок на этом проходе пропускается, а не отбирается у живого агента.
    rows = (
        await session.execute(
            select(
                RangeChunk.id,
                RangeChunk.job_id,
                RangeChunk.start,
                RangeChunk.end,
                RangeChunk.leased_by,
                RangeChunk.attempt,
            )
            .where(
                RangeChunk.status == ChunkStatus.LEASED,
                RangeChunk.lease_expires_at < func.clock_timestamp(),
            )
            .order_by(RangeChunk.id)
            .with_for_update(skip_locked=True)
        )
    ).all()
    exhausted = [r.id for r in rows if r.attempt >= max_attempts]
    returned = [r.id for r in rows if r.attempt < max_attempts]
    if exhausted:
        await session.execute(
            update(RangeChunk)
            .where(RangeChunk.id.in_(exhausted))
            .values(status=ChunkStatus.FAILED, lease_expires_at=None)
            .execution_options(synchronize_session=False)
        )
    if returned:
        await session.execute(
            update(RangeChunk)
            .where(RangeChunk.id.in_(returned))
            .values(status=ChunkStatus.PENDING, leased_by=None, lease_expires_at=None)
            .execution_options(synchronize_session=False)
        )
    exhausted_set = set(exhausted)
    return [
        Reclaimed(r.id, r.job_id, r.start, r.end, r.leased_by, r.id in exhausted_set) for r in rows
    ]
