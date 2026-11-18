"""Элементы: запись результатов проверки id. Коммитит вызывающий код, не репозиторий."""

from collections.abc import Sequence
from dataclasses import dataclass

from shared.protocol import ItemResult
from shared.statuses import ItemStatus
from sqlalchemy import and_, func, literal_column, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Item, MediaMetadata
from coordinator.domain.states import ITEM_RANK

# 5 параметров на элемент и 6 на метаданные: запас до лимита asyncpg в 32767
_BATCH = 2000

_ITEM = Item.__table__.c
_META = MediaMetadata.__table__.c


@dataclass(frozen=True)
class UpsertStats:
    inserted: int  # новые элементы
    updated: int  # существующие, чей статус стал зрелее
    ignored: int  # повторы и устаревшие результаты, ничего не изменившие


def _dedupe(results: Sequence[ItemResult]) -> list[ItemResult]:
    """Один результат на id: зрелейший, а при равенстве последний (ON CONFLICT не любит дубли)."""
    best: dict[int, ItemResult] = {}
    for result in results:
        known = best.get(result.external_id)
        if known is None or ITEM_RANK[result.status] >= ITEM_RANK[known.status]:
            best[result.external_id] = result
    return list(best.values())


def _outranks_stored(excluded_status):
    """SQL-условие «новый статус зрелее сохранённого» по таблице ITEM_RANK."""
    branches = []
    for new, rank in ITEM_RANK.items():
        weaker = [s for s, r in ITEM_RANK.items() if r < rank]
        if weaker:
            branches.append(and_(excluded_status == new, _ITEM.status.in_(weaker)))
    return or_(*branches)


async def upsert_many(
    session: AsyncSession, job_id: int, results: Sequence[ItemResult]
) -> UpsertStats:
    """Записывает результаты проверки id задания: новые элементы создаёт, существующие обновляет.

    Результат заменяет сохранённый, только если его статус зрелее (`ITEM_RANK`): повтор того же
    сообщения и запоздавший старый результат не меняют ничего. Вместе со статусом заменяются
    `http_status` и `error`. Название, ссылки и размер из результата пишутся в `media_metadata`,
    когда есть `page_url`; пустые поля не затирают уже известные.
    """
    unique = _dedupe(results)
    if not unique:
        return UpsertStats(0, 0, 0)

    inserted = updated = 0
    for offset in range(0, len(unique), _BATCH):
        batch = unique[offset : offset + _BATCH]
        stmt = insert(Item).values(
            [
                {
                    "job_id": job_id,
                    "external_id": r.external_id,
                    "status": r.status,
                    "http_status": r.http_status,
                    "error": r.error,
                }
                for r in batch
            ]
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_items_job_id_external_id",
            set_={
                "status": stmt.excluded.status,
                "http_status": stmt.excluded.http_status,
                "error": stmt.excluded.error,
            },
            where=_outranks_stored(stmt.excluded.status),
        ).returning(Item.id, Item.external_id, literal_column("(xmax = 0)").label("inserted"))
        written = (await session.execute(stmt)).all()
        inserted += sum(1 for row in written if row.inserted)
        updated += sum(1 for row in written if not row.inserted)
        await _upsert_metadata(
            session, {row.external_id: row.id for row in written}, {r.external_id: r for r in batch}
        )
    return UpsertStats(inserted, updated, len(unique) - inserted - updated)


async def found_item_ids(
    session: AsyncSession, job_id: int, results: Sequence[ItemResult]
) -> dict[int, int]:
    """external_id -> item_id для результатов `found`: по ним агент просит скачивание.

    Читает из БД, а не из ответа вставки: повтор пачки ничего не изменил бы, но id нужны снова.
    """
    wanted = sorted({r.external_id for r in results if r.status is ItemStatus.FOUND})
    ids: dict[int, int] = {}
    for offset in range(0, len(wanted), _BATCH):
        rows = await session.execute(
            select(Item.external_id, Item.id).where(
                Item.job_id == job_id, Item.external_id.in_(wanted[offset : offset + _BATCH])
            )
        )
        ids.update({row.external_id: row.id for row in rows})
    return ids


async def _upsert_metadata(
    session: AsyncSession, item_ids: dict[int, int], results: dict[int, ItemResult]
) -> None:
    rows = [
        {
            "item_id": item_id,
            "title": results[external_id].title,
            "page_url": results[external_id].page_url,
            "file_url": results[external_id].file_url,
            "poster_url": results[external_id].poster_url,
            "mime": results[external_id].mime,
            "size": results[external_id].size,
        }
        for external_id, item_id in item_ids.items()
        if results[external_id].page_url is not None
    ]
    if not rows:
        return
    stmt = insert(MediaMetadata).values(rows)
    await session.execute(
        stmt.on_conflict_do_update(
            constraint="uq_media_metadata_item_id",
            set_={
                "page_url": stmt.excluded.page_url,
                "title": func.coalesce(stmt.excluded.title, _META.title),
                "file_url": func.coalesce(stmt.excluded.file_url, _META.file_url),
                "poster_url": func.coalesce(stmt.excluded.poster_url, _META.poster_url),
                "mime": func.coalesce(stmt.excluded.mime, _META.mime),
                "size": func.coalesce(stmt.excluded.size, _META.size),
            },
        )
    )


async def reset_checking(
    session: AsyncSession, *, job_id: int, start: int, end: int, to: ItemStatus
) -> int:
    """Элементы блока из `checking` переводит в `to`: агент пропал, не закончив проверку.

    `pending` значит «проверить заново», `failed` значит «блок не удался». Затрагивает только
    `checking`: итоги проверки (`found`, `not_found` и дальше) не откатываются. Возвращает число
    сброшенных.
    """
    if to not in (ItemStatus.PENDING, ItemStatus.FAILED):
        raise ValueError("a stuck item can only go back to pending or to failed")
    result = await session.execute(
        update(Item)
        .where(
            Item.job_id == job_id,
            Item.external_id.between(start, end),
            Item.status == ItemStatus.CHECKING,
        )
        .values(status=to)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount)  # type: ignore[attr-defined]
