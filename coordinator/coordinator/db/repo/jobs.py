"""Чтение заданий и сводки прогресса для API. Запись статусов идёт через services/jobs.py."""

from collections.abc import Collection
from dataclasses import dataclass, field

from shared.statuses import ChunkStatus, DownloadStatus, ItemStatus
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Download, File, Item, MediaMetadata, RangeChunk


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


@dataclass(frozen=True)
class ItemFilter:
    statuses: tuple[ItemStatus, ...] = ()
    id_from: int | None = None
    id_to: int | None = None
    title: str | None = None  # часть названия, без учёта регистра


# Колонки выгрузки: и JSON, и CSV берут их отсюда, порядок один
ITEM_COLUMNS = (
    "external_id",
    "status",
    "http_status",
    "attempts",
    "error",
    "title",
    "page_url",
    "file_url",
    "mime",
    "size",
    "file_path",
    "file_size",
    "sha256",
)


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _items_select(job_id: int, flt: ItemFilter):  # type: ignore[no-untyped-def]
    query = (
        select(
            Item.external_id,
            Item.status,
            Item.http_status,
            Item.attempts,
            Item.error,
            MediaMetadata.title,
            MediaMetadata.page_url,
            MediaMetadata.file_url,
            MediaMetadata.mime,
            MediaMetadata.size,
            File.path.label("file_path"),
            File.size.label("file_size"),
            File.sha256,
        )
        .select_from(Item)
        .outerjoin(MediaMetadata, MediaMetadata.item_id == Item.id)
        .outerjoin(
            Download, (Download.item_id == Item.id) & (Download.status == DownloadStatus.COMPLETED)
        )
        .outerjoin(File, File.download_id == Download.id)
        .where(Item.job_id == job_id)
    )
    if flt.statuses:
        query = query.where(Item.status.in_(flt.statuses))
    if flt.id_from is not None:
        query = query.where(Item.external_id >= flt.id_from)
    if flt.id_to is not None:
        query = query.where(Item.external_id <= flt.id_to)
    if flt.title:
        query = query.where(MediaMetadata.title.ilike(f"%{_like_escape(flt.title)}%", escape="\\"))
    return query


async def count_items(session: AsyncSession, job_id: int, flt: ItemFilter) -> int:
    query = _items_select(job_id, flt).with_only_columns(func.count(Item.id))
    return int(await session.scalar(query) or 0)


async def list_items(
    session: AsyncSession, job_id: int, flt: ItemFilter, *, limit: int, offset: int = 0
) -> list[dict[str, object]]:
    rows = await session.execute(
        _items_select(job_id, flt).order_by(Item.external_id).limit(limit).offset(offset)
    )
    return [dict(r._mapping) for r in rows]


async def items_after(
    session: AsyncSession, job_id: int, flt: ItemFilter, *, after: int | None, limit: int
) -> list[dict[str, object]]:
    """Страница выгрузки по ключу (external_id): не замедляется на больших смещениях."""
    query = _items_select(job_id, flt)
    if after is not None:
        query = query.where(Item.external_id > after)
    rows = await session.execute(query.order_by(Item.external_id).limit(limit))
    return [dict(r._mapping) for r in rows]
