"""Загрузки: разрешение на скачивание (claim) и завершение (done). Коммитит вызывающий код."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any

from shared.statuses import DownloadStatus, ItemStatus
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import text

from coordinator.db.models import Download, File, Item, Job, Media, MediaMetadata
from coordinator.db.repo.chunks import job_is_open_to
from coordinator.domain.states import ITEM_RANK

# Скачивать можно найденный элемент, поставленный в очередь, и тот, чью загрузку уже начали:
# повтор claim от того же агента и перехват после падения другого идут через DOWNLOADING.
_DOWNLOADABLE = frozenset({ItemStatus.FOUND, ItemStatus.DOWNLOAD_QUEUED, ItemStatus.DOWNLOADING})

# Попыток вставки, пока активная загрузка успевает исчезнуть между вставкой и проверкой
_CLAIM_ATTEMPTS = 3


class ClaimOutcome(StrEnum):
    GRANTED = "granted"  # агент может качать (в том числе повтор того же claim)
    BUSY = "busy"  # уже качает другой агент
    ALREADY_COMPLETED = "already_completed"  # файл уже скачан и проверен
    NOT_DOWNLOADABLE = "not_downloadable"  # у элемента нет файла для скачивания
    UNKNOWN_ITEM = "unknown_item"


@dataclass(frozen=True)
class Claim:
    outcome: ClaimOutcome
    download_id: int | None = None

    @property
    def granted(self) -> bool:
        return self.outcome is ClaimOutcome.GRANTED


class DoneOutcome(StrEnum):
    COMPLETED = "completed"
    ALREADY_COMPLETED = "already_completed"  # тот же файл уже записан: повтор безвреден
    NOT_FOUND = "not_found"
    NOT_OWNER = "not_owner"  # загрузка принадлежит другому агенту
    NOT_ACTIVE = "not_active"  # загрузка помечена failed (агент считался пропавшим)
    CONFLICT = "conflict"  # загрузка уже завершена, но с другим файлом


def _below(status: ItemStatus) -> list[ItemStatus]:
    """Статусы элемента, которые зрелее `status` быть не могут: их можно сменить на `status`."""
    return [s for s, rank in ITEM_RANK.items() if rank < ITEM_RANK[status]]


async def _advance_item(session: AsyncSession, item_id: int, status: ItemStatus) -> None:
    await session.execute(
        update(Item)
        .where(Item.id == item_id, Item.status.in_(_below(status)))
        .values(status=status)
        .execution_options(synchronize_session=False)
    )


async def claim(session: AsyncSession, *, item_id: int, worker_id: int) -> Claim:
    """Разрешает агенту скачать файл элемента, если его сейчас никто не качает.

    Атомарно: `INSERT ... ON CONFLICT DO NOTHING` по частичному уникальному индексу активных
    загрузок, поэтому два агента одновременно не получат один файл. Повтор claim от того же
    агента возвращает ту же загрузку. Чужую зависшую загрузку claim не отнимает: её переводит в
    failed reaper, и только после этого файл можно взять снова.
    """
    status = await session.scalar(select(Item.status).where(Item.id == item_id))
    if status is None:
        return Claim(ClaimOutcome.UNKNOWN_ITEM)
    if status is ItemStatus.COMPLETED:
        return Claim(ClaimOutcome.ALREADY_COMPLETED)
    if status not in _DOWNLOADABLE:
        return Claim(ClaimOutcome.NOT_DOWNLOADABLE)

    for _ in range(_CLAIM_ATTEMPTS):
        completed = await session.scalar(
            select(Download.id).where(
                Download.item_id == item_id, Download.status == DownloadStatus.COMPLETED
            )
        )
        if completed is not None:
            return Claim(ClaimOutcome.ALREADY_COMPLETED, completed)
        new_id = await session.scalar(
            insert(Download)
            .values(item_id=item_id, worker_id=worker_id, status=DownloadStatus.DOWNLOADING)
            .on_conflict_do_nothing(
                index_elements=["item_id"], index_where=text("status = 'downloading'")
            )
            .returning(Download.id)
        )
        if new_id is not None:
            await _advance_item(session, item_id, ItemStatus.DOWNLOADING)
            return Claim(ClaimOutcome.GRANTED, new_id)
        active = (
            await session.execute(
                select(Download.id, Download.worker_id).where(
                    Download.item_id == item_id, Download.status == DownloadStatus.DOWNLOADING
                )
            )
        ).one_or_none()
        if active is not None:
            if active.worker_id == worker_id:
                return Claim(ClaimOutcome.GRANTED, active.id)
            return Claim(ClaimOutcome.BUSY, active.id)
        # активная загрузка исчезла между вставкой и проверкой (завершилась или упала): ещё раз
    return Claim(ClaimOutcome.BUSY)


async def done(
    session: AsyncSession,
    *,
    download_id: int,
    worker_id: int,
    path: str,
    size: int,
    sha256: str,
) -> DoneOutcome:
    """Завершает загрузку агента: записывает проверенный файл и переводит элемент в completed.

    Только владелец активной загрузки. Повтор с тем же файлом это `ALREADY_COMPLETED`, а не
    ошибка (at-least-once); завершённая загрузка с другим файлом это `CONFLICT`.
    """
    row = (
        await session.execute(
            select(Download.item_id, Download.worker_id, Download.status)
            .where(Download.id == download_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is None:
        return DoneOutcome.NOT_FOUND
    if row.worker_id != worker_id:
        return DoneOutcome.NOT_OWNER
    if row.status is DownloadStatus.FAILED:
        return DoneOutcome.NOT_ACTIVE
    if row.status is DownloadStatus.COMPLETED:
        same = await session.scalar(
            select(File.id).where(
                File.download_id == download_id,
                File.path == path,
                File.size == size,
                File.sha256 == sha256,
            )
        )
        return DoneOutcome.ALREADY_COMPLETED if same is not None else DoneOutcome.CONFLICT

    await session.execute(
        update(Download)
        .where(Download.id == download_id)
        .values(status=DownloadStatus.COMPLETED, bytes_done=size)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        insert(File)
        .values(download_id=download_id, worker_id=worker_id, path=path, size=size, sha256=sha256)
        .on_conflict_do_nothing(constraint="uq_files_download_id_path")
    )
    await _advance_item(session, row.item_id, ItemStatus.COMPLETED)
    return DoneOutcome.COMPLETED


async def mark_uploaded(
    session: AsyncSession,
    *,
    external_id: int,
    size: int,
    sha256: str,
    key: str,
    thumb_key: str | None = None,
) -> int:
    """Отмечает, что видео залито в S3: `s3_key` и `uploaded_at` у всех файлов с этими байтами.

    Файл определяется id видео и sha256, а не загрузкой: агент после перезапуска знает только
    то, что лежит на томе. Одно и то же видео, скачанное в разных заданиях, лежит в S3 одним
    объектом, поэтому отмечаются все такие файлы. Повтор безвреден. Возвращает число файлов
    (0: такого файла в базе нет, например задание удалено).
    """
    matching = (
        select(Download.id)
        .join(Item, Item.id == Download.item_id)
        .where(Item.external_id == external_id)
    )
    values: dict[str, Any] = {"s3_key": key, "uploaded_at": func.now()}
    if thumb_key is not None:  # повтор без превью не стирает уже записанное
        values["thumb_key"] = thumb_key
    result = await session.execute(
        update(File)
        .where(File.download_id.in_(matching), File.sha256 == sha256, File.size == size)
        .values(values)
        .execution_options(synchronize_session=False)
    )
    marked = int(result.rowcount)  # type: ignore[attr-defined]
    if marked:
        await _upsert_media(
            session, external_id=external_id, size=size, sha256=sha256, key=key, thumb_key=thumb_key
        )
    return marked


async def _upsert_media(
    session: AsyncSession,
    *,
    external_id: int,
    size: int,
    sha256: str,
    key: str,
    thumb_key: str | None,
) -> None:
    """Запись каталога «Загрузок» (11.17): одна на видео, живёт независимо от заданий.

    Название, агент и задание берутся из самой свежей записи файла с этими байтами. Повтор тех же
    байт не двигает время заливки и не стирает превью; другие байты (видео скачали заново) это
    новая заливка.
    """
    origin = (
        await session.execute(
            select(File.worker_id, Item.job_id, MediaMetadata.title)
            .join(Download, Download.id == File.download_id)
            .join(Item, Item.id == Download.item_id)
            .outerjoin(MediaMetadata, MediaMetadata.item_id == Item.id)
            .where(Item.external_id == external_id, File.sha256 == sha256, File.size == size)
            .order_by(File.created_at.desc())
            .limit(1)
        )
    ).one_or_none()
    stmt = insert(Media).values(
        external_id=external_id,
        title=None if origin is None else origin.title,
        size=size,
        sha256=sha256,
        s3_key=key,
        thumb_key=thumb_key,
        worker_id=None if origin is None else origin.worker_id,
        job_id=None if origin is None else origin.job_id,
    )
    same_bytes = Media.sha256 == stmt.excluded.sha256
    await session.execute(
        stmt.on_conflict_do_update(
            constraint="uq_media_external_id",
            set_={
                "size": stmt.excluded.size,
                "sha256": stmt.excluded.sha256,
                "s3_key": stmt.excluded.s3_key,
                "thumb_key": func.coalesce(stmt.excluded.thumb_key, Media.thumb_key),
                "title": func.coalesce(stmt.excluded.title, Media.title),
                "uploaded_at": case((same_bytes, Media.uploaded_at), else_=func.now()),
                "worker_id": func.coalesce(stmt.excluded.worker_id, Media.worker_id),
                "job_id": func.coalesce(stmt.excluded.job_id, Media.job_id),
            },
        )
    )


async def item_context(session: AsyncSession, download_id: int) -> tuple[int, int] | None:
    """(job_id, external_id) элемента загрузки: для записи в журнал событий."""
    row = (
        await session.execute(
            select(Item.job_id, Item.external_id)
            .join(Download, Download.item_id == Item.id)
            .where(Download.id == download_id)
        )
    ).one_or_none()
    return None if row is None else (row.job_id, row.external_id)


async def touch_active(
    session: AsyncSession, *, worker_id: int, reported: Sequence[tuple[int, int]]
) -> int:
    """Отмечает живые загрузки агента по его heartbeat: (item_id, bytes_done) из его отчёта.

    Это сигнал «агент ещё качает»: пока он приходит, `updated_at` свежий и reaper загрузку не
    трогает. Чужие, уже завершённые и неизвестные загрузки игнорируются. Возвращает число
    отмеченных.
    """
    touched = 0
    for item_id, bytes_done in reported:
        result = await session.execute(
            update(Download)
            .where(
                Download.item_id == item_id,
                Download.worker_id == worker_id,
                Download.status == DownloadStatus.DOWNLOADING,
            )
            .values(
                bytes_done=func.greatest(Download.bytes_done, bytes_done),
                updated_at=func.clock_timestamp(),
            )
            .execution_options(synchronize_session=False)
        )
        touched += result.rowcount  # type: ignore[attr-defined]
    return touched


async def fail_stale(
    session: AsyncSession, *, stale_for_s: float, max_attempts: int
) -> list[tuple[int, int, int | None]]:
    """Загрузки, о которых агент давно не сообщает, переводит в failed (reaper).

    Это упавший, перезапущенный или потерявший связь агент: загрузка осталась `downloading`, а
    качает её никто. Элемент возвращается в `download_queued`, чтобы файл можно было взять снова
    (claim это разрешает). Если неудачных попыток по элементу уже `max_attempts`, он становится
    `failed`: видео, которое не качается ни у кого, не должно ходить по кругу вечно. Возвращает
    (download_id, item_id, worker_id) потерянных загрузок.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    rows = (
        await session.execute(
            update(Download)
            .where(
                Download.status == DownloadStatus.DOWNLOADING,
                Download.updated_at < func.clock_timestamp() - timedelta(seconds=stale_for_s),
            )
            .values(status=DownloadStatus.FAILED)
            .returning(Download.id, Download.item_id, Download.worker_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    if rows:
        item_ids = [r.item_id for r in rows]
        failures = dict(
            (
                await session.execute(
                    select(Download.item_id, func.count())
                    .where(Download.item_id.in_(item_ids), Download.status == DownloadStatus.FAILED)
                    .group_by(Download.item_id)
                )
            ).all()
        )
        exhausted = [i for i in item_ids if failures.get(i, 0) >= max_attempts]
        retry = [i for i in item_ids if i not in set(exhausted)]
        for ids, status in ((exhausted, ItemStatus.FAILED), (retry, ItemStatus.DOWNLOAD_QUEUED)):
            if ids:
                await session.execute(
                    update(Item)
                    .where(Item.id.in_(ids), Item.status == ItemStatus.DOWNLOADING)
                    .values(status=status)
                    .execution_options(synchronize_session=False)
                )
    return [(r.id, r.item_id, r.worker_id) for r in rows]


@dataclass(frozen=True)
class Orphan:
    """Элемент, чью загрузку никто не ведёт: агент ставит его в свою очередь."""

    item_id: int
    external_id: int
    manifest_url: str
    title: str | None
    poster_url: str | None = None


async def orphans(
    session: AsyncSession, *, worker_id: int, limit: int, found_older_than_s: float
) -> list[Orphan]:
    """Элементы выполняющихся заданий, которые надо скачать, но которых никто не качает.

    Два случая. `download_queued`: загрузку потерял reaper (агент упал или пропал). `found`
    старше `found_older_than_s`: агент нашёл видео и пропал, не успев начать скачивание; более
    свежие `found` ещё стоят в очереди у нашедшего их агента, их не отбираем. Элемент без ссылки
    на файл не годится. Скачанные и качаемые прямо сейчас пропускаются; если два агента получат
    один элемент, `claim` пропустит только одного.

    Берутся только задания, открытые этому агенту: без списка агентов у задания это любой агент,
    иначе только перечисленные (то же правило, что при выдаче блоков). Иначе агент, которому
    задание не назначено, брал бы его видео, не мог скачать (другая цель) и сжигал попытки.
    """
    busy = (
        select(Download.id)
        .where(
            Download.item_id == Item.id,
            Download.status.in_([DownloadStatus.DOWNLOADING, DownloadStatus.COMPLETED]),
        )
        .exists()
    )
    old_found = and_(
        Item.status == ItemStatus.FOUND,
        Item.updated_at < func.clock_timestamp() - timedelta(seconds=found_older_than_s),
    )
    rows = await session.execute(
        select(
            Item.id,
            Item.external_id,
            MediaMetadata.file_url,
            MediaMetadata.title,
            MediaMetadata.poster_url,
        )
        .join(Job, Job.id == Item.job_id)
        .join(MediaMetadata, MediaMetadata.item_id == Item.id)
        .where(
            job_is_open_to(worker_id),
            or_(Item.status == ItemStatus.DOWNLOAD_QUEUED, old_found),
            MediaMetadata.file_url.is_not(None),
            ~busy,
        )
        .order_by(Item.id)
        .limit(limit)
    )
    return [Orphan(r.id, r.external_id, r.file_url, r.title, r.poster_url) for r in rows]
