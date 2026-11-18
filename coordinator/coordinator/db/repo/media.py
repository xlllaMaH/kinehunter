"""Каталог скачанных видео для страницы «Загрузки» (11.08): поиск и выбор одного видео.

Одна строка на видео (`external_id`): если оно скачано в нескольких заданиях, берётся файл, который
уже залит в хранилище, среди таких тот, у которого есть превью, а среди равных самый свежий.
«Доступно» значит «залито в S3» (`files.uploaded_at`): смотреть можно только такое.
Читает только базу, хранилище не трогает.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Download, File, Item, MediaMetadata, Worker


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


def _latest(external_id: int | None = None) -> Any:
    """Подзапрос: по одному лучшему файлу на каждое видео (или на одно, если задан id)."""
    stmt = (
        select(
            Item.external_id.label("external_id"),
            MediaMetadata.title.label("title"),
            File.size.label("size"),
            File.sha256.label("sha256"),
            File.s3_key.label("s3_key"),
            File.thumb_key.label("thumb_key"),
            File.uploaded_at.label("uploaded_at"),
            File.created_at.label("downloaded_at"),
            Worker.name.label("worker_name"),
        )
        .select_from(File)
        .join(Download, Download.id == File.download_id)
        .join(Item, Item.id == Download.item_id)
        .outerjoin(MediaMetadata, MediaMetadata.item_id == Item.id)
        .outerjoin(Worker, Worker.id == File.worker_id)
        .ext(distinct_on(Item.external_id))
        .order_by(
            Item.external_id,
            File.uploaded_at.is_not(None).desc(),
            File.thumb_key.is_not(None).desc(),  # строка с превью лучше свежей без него
            File.created_at.desc(),
        )
    )
    if external_id is not None:
        stmt = stmt.where(Item.external_id == external_id)
    return stmt.subquery("latest")


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filtered(query: str | None, available_only: bool) -> Select[Any]:
    latest = _latest()
    stmt = select(latest)
    if available_only:
        stmt = stmt.where(latest.c.uploaded_at.is_not(None))
    text = (query or "").strip()
    if text:
        conditions = [latest.c.title.ilike(f"%{_escape_like(text)}%", escape="\\")]
        if text.isascii() and text.isdigit() and len(text) <= 18:
            conditions.append(latest.c.external_id == int(text))
        stmt = stmt.where(or_(*conditions))
    return stmt


async def search(
    session: AsyncSession,
    *,
    query: str | None,
    available_only: bool,
    limit: int,
    offset: int,
) -> tuple[list[MediaRow], int]:
    """Страница каталога и общее число подходящих видео. Новые сверху."""
    base = _filtered(query, available_only).subquery("media")
    total = int(await session.scalar(select(func.count()).select_from(base)) or 0)
    rows = (
        await session.execute(
            select(base)
            .order_by(
                func.coalesce(base.c.uploaded_at, base.c.downloaded_at).desc(),
                base.c.external_id.desc(),
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return [MediaRow(**row._mapping) for row in rows], total


async def get(session: AsyncSession, external_id: int) -> MediaRow | None:
    latest = _latest(external_id)
    row = (await session.execute(select(latest))).one_or_none()
    return None if row is None else MediaRow(**row._mapping)
