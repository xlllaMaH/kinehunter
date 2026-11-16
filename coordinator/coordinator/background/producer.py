"""Producer: дорезает блоки у выполняющихся заданий, чтобы свободные не кончались (5.16).

Бесконечный диапазон нельзя нарезать целиком, а агенты не должны ждать блок. Раз в
`producer_interval_s` секунд для каждого выполняющегося задания считаются свободные блоки
(`pending`); если их меньше запаса `producer_reserve_per_agent × число агентов online`,
создаются недостающие, подряд после уже созданных. Приостановленные, остановленные и
завершённые задания не трогаются. Проход идёт в транзакции под advisory-блокировкой.
"""

import asyncio
import logging
from dataclasses import dataclass

from shared.statuses import ChunkStatus, JobStatus
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coordinator.background.loop import run_periodically
from coordinator.config import Settings
from coordinator.db.models import Job, RangeChunk
from coordinator.db.repo import chunks, events, workers
from coordinator.domain.chunking import next_chunks
from coordinator.domain.enums import OperationResult
from coordinator.domain.ranges import IdRange

logger = logging.getLogger("coordinator.producer")

# Произвольное постоянное число: ключ advisory-блокировки «сейчас режет один координатор»
PRODUCER_LOCK_ID = 5_016_001


@dataclass(frozen=True)
class ProduceResult:
    chunks_created: int = 0
    jobs_extended: int = 0

    @property
    def idle(self) -> bool:
        return self.chunks_created == 0


def reserve_target(settings: Settings, agents_online: int) -> int:
    """Сколько свободных блоков держать: запас на агента × число агентов (минимум один агент)."""
    return settings.producer_reserve_per_agent * max(1, agents_online)


async def produce(session: AsyncSession, settings: Settings) -> ProduceResult:
    """Один проход в транзакции вызывающего. Коммитит вызывающий код."""
    if not await session.scalar(select(func.pg_try_advisory_xact_lock(PRODUCER_LOCK_ID))):
        return ProduceResult()  # режет другой координатор

    target = reserve_target(settings, len(await workers.online_threads(session)))
    running = (
        await session.scalars(
            select(Job).where(Job.status == JobStatus.RUNNING).order_by(Job.id).with_for_update()
        )
    ).all()

    created_total = jobs_extended = 0
    for job in running:
        free = int(
            await session.scalar(
                select(func.count()).where(
                    RangeChunk.job_id == job.id, RangeChunk.status == ChunkStatus.PENDING
                )
            )
            or 0
        )
        if free >= target:
            continue
        last_end = await session.scalar(
            select(func.max(RangeChunk.end)).where(RangeChunk.job_id == job.id)
        )
        specs = next_chunks(
            IdRange(job.range_start, job.range_end),
            job.chunk_size,
            target - free,
            from_id=None if last_end is None else last_end + 1,
        )
        if not specs:
            continue  # диапазон кончился: резать нечего (завершает задание отдельная логика)
        created = await chunks.create_many(session, job.id, specs)
        created_total += created
        jobs_extended += 1
        await events.record(
            session,
            operation="chunks_produced",
            result=OperationResult.SUCCESS,
            job_id=job.id,
            message=f"{created} chunks from {specs[0].start} (free {free}, reserve {target})",
        )
    return ProduceResult(created_total, jobs_extended)


async def produce_once(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> ProduceResult:
    async with session_factory() as session, session.begin():
        return await produce(session, settings)


async def producer_loop(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, stop: asyncio.Event
) -> None:
    async def step() -> None:
        result = await produce_once(session_factory, settings)
        if not result.idle:
            logger.info(
                "producer: %d chunks for %d jobs", result.chunks_created, result.jobs_extended
            )

    await run_periodically(
        "producer",
        step,
        interval_s=settings.producer_interval_s,
        startup_grace_s=0,
        stop=stop,
    )
