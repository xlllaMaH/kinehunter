"""Жизненный цикл заданий в фоне: pausing / stopping до paused / stopped (6.06, 6.07),
автозавершение и стоп-условия (6.08).

Раз в `lifecycle_interval_s` секунд проход в одной транзакции под advisory-блокировкой. Агенты
возвращают блоки сами (дорабатывают при мягкой паузе, бросают по cancel при остановке), а
пропавших агентов убирает reaper, поэтому «блоков в аренде не осталось» рано или поздно наступает.
"""

import asyncio
import logging

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coordinator.background.loop import run_periodically
from coordinator.config import Settings
from coordinator.services import jobs as jobs_service

logger = logging.getLogger("coordinator.lifecycle")

# Произвольное постоянное число: ключ advisory-блокировки «сейчас ведёт один координатор»
LIFECYCLE_LOCK_ID = 5_061_001


async def tick(session: AsyncSession) -> list[int]:
    """Один проход в транзакции вызывающего. Возвращает id заданий, сменивших статус."""
    if not await session.scalar(select(func.pg_try_advisory_xact_lock(LIFECYCLE_LOCK_ID))):
        return []
    changed = await jobs_service.settle_jobs(session)
    changed += [job_id for job_id, _ in await jobs_service.evaluate_running_jobs(session)]
    return changed


async def tick_once(session_factory: async_sessionmaker[AsyncSession]) -> list[int]:
    async with session_factory() as session, session.begin():
        return await tick(session)


async def lifecycle_loop(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    async def step() -> None:
        changed = await tick_once(session_factory)
        if changed:
            logger.info("lifecycle: jobs settled %s", changed)

    await run_periodically(
        "lifecycle",
        step,
        interval_s=settings.lifecycle_interval_s,
        startup_grace_s=0,
        stop=stop,
    )
