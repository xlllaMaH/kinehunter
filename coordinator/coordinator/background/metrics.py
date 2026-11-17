"""Снимки ресурсов агентов в `worker_metrics` раз в 30 секунд (6.17).

Источник это последний heartbeat агента (снимок в Redis): координатор сам агентов не опрашивает.
Агент без свежего снимка (offline) в этот проход не записывается. Старые снимки раз в час
удаляются, чтобы таблица не росла бесконечно. Проход идёт под advisory-блокировкой.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coordinator.background.loop import run_periodically
from coordinator.config import Settings
from coordinator.db.models import Worker, WorkerMetric
from coordinator.services import live

logger = logging.getLogger("coordinator.metrics")

# Произвольное постоянное число: ключ advisory-блокировки «сейчас пишет один координатор»
METRICS_LOCK_ID = 5_017_001
# Чистка раз в столько проходов (при интервале 30 с это час)
PRUNE_EVERY = 120


async def snapshot_metrics(
    session: AsyncSession, redis: Redis, *, now: datetime | None = None
) -> int:
    """Пишет по снимку на каждого агента со свежим heartbeat. Возвращает, сколько записано."""
    if not await session.scalar(select(func.pg_try_advisory_xact_lock(METRICS_LOCK_ID))):
        return 0  # пишет другой координатор
    ts = now or datetime.now(UTC)
    written = 0
    for worker_id in await session.scalars(select(Worker.id).order_by(Worker.id)):
        snapshot = await live.load_worker_snapshot(redis, worker_id)
        resources = snapshot.get("resources") if snapshot else None
        if not resources:
            continue
        metrics = dict(resources)
        metrics["downloads_active"] = len(snapshot.get("downloads") or [])  # type: ignore[union-attr]
        metrics["leased_chunks"] = snapshot.get("leased_chunks", 0)  # type: ignore[union-attr]
        session.add(WorkerMetric(worker_id=worker_id, ts=ts, metrics=metrics))
        written += 1
    await session.flush()
    return written


async def prune(session: AsyncSession, *, retention_days: int, now: datetime | None = None) -> int:
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    result = await session.execute(delete(WorkerMetric).where(WorkerMetric.ts < cutoff))
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def metrics_loop(
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    settings: Settings,
    stop: asyncio.Event,
) -> None:
    passes = 0

    async def step() -> None:
        nonlocal passes
        async with session_factory() as session, session.begin():
            await snapshot_metrics(session, redis)
            if passes % PRUNE_EVERY == 0:
                removed = await prune(session, retention_days=settings.metrics_retention_days)
                if removed:
                    logger.info("metrics: pruned %d old snapshots", removed)
        passes += 1

    await run_periodically(
        "metrics",
        step,
        interval_s=settings.metrics_interval_s,
        startup_grace_s=settings.metrics_interval_s,
        stop=stop,
    )
