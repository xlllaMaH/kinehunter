"""Загрузки: разрешение на скачивание (claim) и завершение (done). Коммитит вызывающий код."""

from dataclasses import dataclass
from enum import StrEnum

from shared.statuses import DownloadStatus, ItemStatus
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import text

from coordinator.db.models import Download, File, Item
from coordinator.domain.states import ITEM_RANK

_DOWNLOADABLE = frozenset({ItemStatus.FOUND, ItemStatus.DOWNLOAD_QUEUED, ItemStatus.DOWNLOADING})

_CLAIM_ATTEMPTS = 3


class ClaimOutcome(StrEnum):
    GRANTED = "granted"
    BUSY = "busy"
    ALREADY_COMPLETED = "already_completed"
    NOT_DOWNLOADABLE = "not_downloadable"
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
    ALREADY_COMPLETED = "already_completed"
    NOT_FOUND = "not_found"
    NOT_OWNER = "not_owner"
    NOT_ACTIVE = "not_active"
    CONFLICT = "conflict"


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
