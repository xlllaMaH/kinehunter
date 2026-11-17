"""Агрегатор живых цифр: раз в 2 секунды скорость, ETA и счётчики в Redis (6.15).

Потеря Redis ничего не ломает: проход просто не записывается, а цифры вернутся со следующим.
Проход идёт под advisory-блокировкой: два координатора не будут считать скорость вдвоём.
"""

import asyncio
import logging

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coordinator.background.loop import run_periodically
from coordinator.config import Settings
from coordinator.services import aggregate

logger = logging.getLogger("coordinator.aggregator")

# Произвольное постоянное число: ключ advisory-блокировки «сейчас считает один координатор»
AGGREGATOR_LOCK_ID = 5_015_001


async def aggregate_once(session_factory: async_sessionmaker[AsyncSession], redis: Redis) -> bool:
    """Один проход. False, если считает другой координатор."""
    async with session_factory() as session, session.begin():
        if not await session.scalar(select(func.pg_try_advisory_xact_lock(AGGREGATOR_LOCK_ID))):
            return False
        snapshot = await aggregate.collect(session, redis)
    await aggregate.publish(redis, snapshot)
    return True


async def aggregator_loop(
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    settings: Settings,
    stop: asyncio.Event,
) -> None:
    async def step() -> None:
        await aggregate_once(session_factory, redis)

    await run_periodically(
        "aggregator",
        step,
        interval_s=settings.aggregator_interval_s,
        startup_grace_s=0,
        stop=stop,
    )
