"""Каталог скачанных видео для страницы «Загрузки» (11.08, 11.17): поиск и выбор одного видео.

Основа это таблица `media`: одна строка на видео, залитое в хранилище, не зависит от заданий (после
удаления задания видео остаётся). Видео, которое скачано, но ещё лежит только на агенте, берётся из
`files` (лучший файл на id) и помечается недоступным. «Доступно» значит «есть в хранилище».
Читает только базу, хранилище не трогает.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Select, cast, delete, func, null, or_, select, union_all
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Download, File, Item, Media, MediaMetadata, Worker


@dataclass(frozen=True)
class MediaRow:
    external_id: int
    title: str | None
    size: int
    sha256: str
    s3_key: str | None
    thumb_key: str | None
    uploaded_at: datetime | None
    downloaded_at: datetime
    worker_name: str | None

    @property
    def available(self) -> bool:
        return self.uploaded_at is not None and self.s3_key is not None


_COLUMNS = (
    "external_id",
    "title",
    "size",
    "sha256",
    "s3_key",
    "thumb_key",
    "uploaded_at",
    "downloaded_at",
    "worker_name",
)


def _stored(external_id: int | None = None) -> Select[Any]:
    """Видео, которые уже в хранилище (таблица media)."""
    stmt = select(
        Media.external_id.label("external_id"),
        Media.title.label("title"),
        Media.size.label("size"),
        Media.sha256.label("sha256"),
        Media.s3_key.label("s3_key"),
        Media.thumb_key.label("thumb_key"),
        Media.uploaded_at.label("uploaded_at"),
        Media.created_at.label("downloaded_at"),
        Worker.name.label("worker_name"),
    ).outerjoin(Worker, Worker.id == Media.worker_id)
    if external_id is not None:
        stmt = stmt.where(Media.external_id == external_id)
    return stmt


def _only_on_agent(external_id: int | None = None) -> Select[Any]:
    """Скачанные, но не залитые видео: лучший файл на id из `files`, которого нет в media."""
    best = (
        select(
            Item.external_id.label("external_id"),
            MediaMetadata.title.label("title"),
            File.size.label("size"),
            File.sha256.label("sha256"),
            File.created_at.label("downloaded_at"),
            Worker.name.label("worker_name"),
        )
        .select_from(File)
        .join(Download, Download.id == File.download_id)
        .join(Item, Item.id == Download.item_id)
        .outerjoin(MediaMetadata, MediaMetadata.item_id == Item.id)
        .outerjoin(Worker, Worker.id == File.worker_id)
        .where(~select(Media.id).where(Media.external_id == Item.external_id).exists())
        .ext(distinct_on(Item.external_id))
        .order_by(Item.external_id, File.created_at.desc())
    )
    if external_id is not None:
        best = best.where(Item.external_id == external_id)
    sub = best.subquery("agent_only")
    return select(
        sub.c.external_id,
        sub.c.title,
        sub.c.size,
        sub.c.sha256,
        cast(null(), Media.s3_key.type).label("s3_key"),
        cast(null(), Media.thumb_key.type).label("thumb_key"),
        cast(null(), Media.uploaded_at.type).label("uploaded_at"),
        sub.c.downloaded_at,
        sub.c.worker_name,
    )


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _catalog(available_only: bool) -> Any:
    stmt = _stored() if available_only else union_all(_stored(), _only_on_agent())
    return stmt.subquery("catalog")


async def search(
    session: AsyncSession,
    *,
    query: str | None,
    available_only: bool,
    limit: int,
    offset: int,
) -> tuple[list[MediaRow], int]:
    """Страница каталога и общее число подходящих видео. Новые сверху."""
    catalog = _catalog(available_only)
    conditions = []
    text = (query or "").strip()
    if text:
        like = [catalog.c.title.ilike(f"%{_escape_like(text)}%", escape="\\")]
        if text.isascii() and text.isdigit() and len(text) <= 18:
            like.append(catalog.c.external_id == int(text))
        conditions.append(or_(*like))
    total = int(
        await session.scalar(select(func.count()).select_from(catalog).where(*conditions)) or 0
    )
    rows = (
        await session.execute(
            select(catalog)
            .where(*conditions)
            .order_by(
                func.coalesce(catalog.c.uploaded_at, catalog.c.downloaded_at).desc(),
                catalog.c.external_id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return [MediaRow(**{k: row._mapping[k] for k in _COLUMNS}) for row in rows], total


async def get(session: AsyncSession, external_id: int) -> MediaRow | None:
    for stmt in (_stored(external_id), _only_on_agent(external_id)):
        row = (await session.execute(stmt)).first()
        if row is not None:
            return MediaRow(**{k: row._mapping[k] for k in _COLUMNS})
    return None


async def storage_usage(session: AsyncSession) -> tuple[int, int]:
    """Сколько видео в хранилище и сколько байт они занимают (по таблице `media`)."""
    row = (
        await session.execute(select(func.count(Media.id), func.coalesce(func.sum(Media.size), 0)))
    ).one()
    return int(row[0]), int(row[1])


async def get_stored(session: AsyncSession, external_id: int) -> Media | None:
    """Строка таблицы media (для удаления): только то, что уже в хранилище."""
    return await session.scalar(select(Media).where(Media.external_id == external_id))


async def stored_for_job(session: AsyncSession, job_id: int) -> list[Media]:
    """Видео задания в хранилище: те, что залиты из этого задания или найдены в его элементах."""
    in_job = select(Item.external_id).where(Item.job_id == job_id)
    rows = await session.scalars(
        select(Media).where(or_(Media.job_id == job_id, Media.external_id.in_(in_job)))
    )
    return list(rows)


async def forget_files(session: AsyncSession, external_ids: list[int]) -> int:
    """Убирает записи файлов этих видео (они указывали на удалённые данные).

    Иначе удалённое видео вернулось бы в список как «только на агенте». Элементы заданий остаются.
    """
    if not external_ids:
        return 0
    downloads = (
        select(Download.id)
        .join(Item, Item.id == Download.item_id)
        .where(Item.external_id.in_(external_ids))
    )
    result = await session.execute(delete(File).where(File.download_id.in_(downloads)))
    return int(result.rowcount)  # type: ignore[attr-defined]


async def forget(session: AsyncSession, external_ids: list[int]) -> int:
    """Убирает записи каталога (после того как объекты в хранилище удалены). Возвращает число."""
    if not external_ids:
        return 0
    result = await session.execute(delete(Media).where(Media.external_id.in_(external_ids)))
    return int(result.rowcount)  # type: ignore[attr-defined]
