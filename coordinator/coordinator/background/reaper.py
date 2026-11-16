"""Reaper: фоновая уборка за пропавшими агентами (5.12).

Раз в `reaper_interval_s` секунд: агентов без heartbeat делает offline, блоки с истёкшей арендой
возвращает в очередь (или помечает failed, если попытки кончились), застрявшие проверки id
возвращает в `pending`, а загрузки, о которых агент молчит, переводит в failed и возвращает элемент
в `download_queued`. Каждый проход идёт в одной транзакции под advisory-блокировкой: два
координатора не уберут одно и то же дважды.
"""

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field

from shared.statuses import ItemStatus
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coordinator.config import Settings
from coordinator.db.repo import chunks, downloads, events, items, workers
from coordinator.domain.enums import EventLevel, OperationResult

logger = logging.getLogger("coordinator.reaper")

# Произвольное постоянное число: ключ advisory-блокировки «сейчас убирает один координатор»
REAPER_LOCK_ID = 5_012_001


@dataclass(frozen=True)
class ReapResult:
    workers_offline: list[str] = field(default_factory=list)
    chunks_returned: int = 0
    chunks_failed: int = 0
    items_reset: int = 0
    downloads_failed: int = 0

    @property
    def idle(self) -> bool:
        return not (
            self.workers_offline
            or self.chunks_returned
            or self.chunks_failed
            or self.items_reset
            or self.downloads_failed
        )


async def reap(session: AsyncSession, settings: Settings) -> ReapResult:
    """Один проход уборки в транзакции вызывающего. Коммитит вызывающий код."""
    if not await session.scalar(select(func.pg_try_advisory_xact_lock(REAPER_LOCK_ID))):
        return ReapResult()  # уборку уже ведёт другой координатор

    silent = await workers.mark_silent_offline(
        session, silent_for_s=settings.worker_offline_after_s
    )
    for worker_id, name in silent:
        await events.record(
            session,
            operation="worker_offline",
            result=OperationResult.SUCCESS,
            level=EventLevel.WARNING,
            worker_id=worker_id,
            message=f"{name}: no heartbeat for {settings.worker_offline_after_s:g} s",
        )

    reclaimed = await chunks.reclaim_expired(session, max_attempts=settings.chunk_max_attempts)
    items_reset = 0
    for block in reclaimed:
        items_reset += await items.reset_checking(
            session,
            job_id=block.job_id,
            start=block.start,
            end=block.end,
            to=ItemStatus.FAILED if block.failed else ItemStatus.PENDING,
        )
        await events.record(
            session,
            operation="chunk_failed" if block.failed else "chunk_reclaimed",
            result=OperationResult.FAILURE if block.failed else OperationResult.SUCCESS,
            level=EventLevel.ERROR if block.failed else EventLevel.WARNING,
            job_id=block.job_id,
            worker_id=block.worker_id,
            chunk_id=block.chunk_id,
            message="lease expired",
        )

    lost = await downloads.fail_stale(session, stale_for_s=settings.download_stale_s)
    for download_id, item_id, worker_id in lost:
        await events.record(
            session,
            operation="download_lost",
            result=OperationResult.FAILURE,
            level=EventLevel.WARNING,
            worker_id=worker_id,
            message=f"download {download_id} of item {item_id}: no word from the agent",
        )

    failed = sum(block.failed for block in reclaimed)
    return ReapResult(
        workers_offline=[name for _, name in silent],
        chunks_returned=len(reclaimed) - failed,
        chunks_failed=failed,
        items_reset=items_reset,
        downloads_failed=len(lost),
    )


async def reap_once(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> ReapResult:
    async with session_factory() as session, session.begin():
        return await reap(session, settings)


async def reaper_loop(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    """Проходы уборки до сигнала остановки. Сбой одного прохода не роняет цикл."""
    logger.info(
        "reaper started: every %g s, first pass in %g s",
        settings.reaper_interval_s,
        settings.reaper_startup_grace_s,
    )
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=settings.reaper_startup_grace_s)
    while not stop.is_set():
        try:
            result = await reap_once(session_factory, settings)
            if not result.idle:
                logger.warning(
                    "reaper: offline=%s chunks returned=%d failed=%d items=%d downloads=%d",
                    result.workers_offline,
                    result.chunks_returned,
                    result.chunks_failed,
                    result.items_reset,
                    result.downloads_failed,
                )
        except Exception:
            logger.exception("reaper pass failed")
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.reaper_interval_s)
    logger.info("reaper stopped")
