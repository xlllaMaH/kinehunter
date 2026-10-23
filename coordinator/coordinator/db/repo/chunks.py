"""Блоки диапазона: создание пачки. Коммитит вызывающий код, не репозиторий."""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Job, RangeChunk
from coordinator.domain.chunking import ChunkSpec

# asyncpg принимает не больше 32767 параметров в запросе; на блок идёт 4 параметра
_INSERT_BATCH = 5000


class JobNotFoundError(LookupError):
    """Задания с таким id нет."""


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
