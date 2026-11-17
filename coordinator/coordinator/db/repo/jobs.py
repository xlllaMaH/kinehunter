"""Чтение заданий и сводки прогресса для API. Запись статусов идёт через services/jobs.py."""

from collections.abc import Collection
from dataclasses import dataclass, field

from shared.statuses import ChunkStatus
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Item, RangeChunk


@dataclass
class Progress:
    ids_processed: int = 0
    chunks: dict[str, int] = field(default_factory=dict)
    items: dict[str, int] = field(default_factory=dict)


async def progress_for(session: AsyncSession, job_ids: Collection[int]) -> dict[int, Progress]:
    """Сводка по заданиям одним запросом на таблицу: блоки по статусам, обработанные id, items.

    Обработанные id считаются по блокам: у выданного блока это `next_id - start`, у закрытого весь
    блок. Бесконечное задание тоже считается, его блоки создаются порциями.
    """
    result = {job_id: Progress() for job_id in job_ids}
    if not result:
        return result
    processed = case(
        (RangeChunk.status == ChunkStatus.DONE, RangeChunk.end - RangeChunk.start + 1),
        else_=RangeChunk.next_id - RangeChunk.start,
    )
    chunk_rows = await session.execute(
        select(RangeChunk.job_id, RangeChunk.status, func.count(), func.sum(processed))
        .where(RangeChunk.job_id.in_(result))
        .group_by(RangeChunk.job_id, RangeChunk.status)
    )
    for job_id, status, count, done in chunk_rows:
        result[job_id].chunks[status.value] = count
        result[job_id].ids_processed += int(done or 0)
    item_rows = await session.execute(
        select(Item.job_id, Item.status, func.count())
        .where(Item.job_id.in_(result))
        .group_by(Item.job_id, Item.status)
    )
    for job_id, status, count in item_rows:
        result[job_id].items[status.value] = count
    return result
