"""ВРЕМЕННО (этап 3): создать задание и его блоки прямо в БД. Удаляется в этапе 6 (POST /api/jobs).

Нужен, чтобы пройти путь агента (register, lease, progress, complete) до появления API заданий.

    make job ARGS="--range [0,999] --chunk-size 100 --name demo"
    make job ARGS="--from 0 --to 4999"
    make job ARGS="--range 1000" --first-chunks 20     (бесконечный диапазон: первые 20 блоков)

Задание создаётся сразу в статусе running, чтобы агенты могли брать блоки.
"""

import argparse
import asyncio
import logging
import sys
from datetime import UTC, datetime

from coordinator.config import get_settings
from coordinator.db.models import Job
from coordinator.db.repo import chunks
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.chunking import ChunkingError, next_chunks, split_range
from coordinator.domain.ranges import IdRange, RangeError, parse_range, range_from_options
from shared.statuses import JobStatus
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("create_job")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Создать задание и блоки (временный скрипт)")
    parser.add_argument("--range", dest="range_text", help="[A,B], [A,], A или пусто")
    parser.add_argument("--from", dest="range_from", type=int, help="начало диапазона")
    parser.add_argument("--to", dest="range_to", type=int, help="конец диапазона включительно")
    parser.add_argument("--chunk-size", type=int, default=1000, help="размер блока (1000)")
    parser.add_argument("--name", default="manual job", help="название задания")
    parser.add_argument(
        "--first-chunks",
        type=int,
        default=10,
        help="сколько блоков создать для бесконечного диапазона (10)",
    )
    parser.add_argument(
        "--status",
        choices=[s.value for s in JobStatus],
        default=JobStatus.RUNNING.value,
        help="статус задания (running)",
    )
    return parser


def resolve_range(args: argparse.Namespace) -> IdRange:
    uses_options = args.range_from is not None or args.range_to is not None
    if uses_options and args.range_text is not None:
        raise RangeError("use either --range or --from/--to, not both")
    if uses_options:
        return range_from_options(args.range_from, args.range_to)
    return parse_range(args.range_text)


async def create_job(
    session: AsyncSession,
    id_range: IdRange,
    *,
    chunk_size: int,
    name: str,
    status: JobStatus,
    first_chunks: int,
) -> tuple[int, int]:
    """Создаёт задание и блоки. Возвращает (id задания, сколько блоков создано).

    Для бесконечного диапазона создаётся `first_chunks` блоков, остальные дорежет producer
    (этап 5). Конечный диапазон режется целиком.
    """
    if first_chunks < 1:
        raise ChunkingError("first_chunks must be at least 1")
    if id_range.is_infinite:
        specs = next_chunks(id_range, chunk_size, first_chunks)
    else:
        specs = split_range(id_range, chunk_size)  # огромные диапазоны отклоняет сама
    job = Job(
        name=name,
        range_start=id_range.start,
        range_end=id_range.end,
        status=status,
        chunk_size=chunk_size,
        started_at=datetime.now(UTC) if status is JobStatus.RUNNING else None,
    )
    session.add(job)
    await session.flush()
    created = await chunks.create_many(session, job.id, specs)
    return job.id, created


async def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = build_parser().parse_args(argv)
    try:
        id_range = resolve_range(args)
    except RangeError as exc:
        logger.error("create_job: %s", exc)
        return 2

    engine = create_engine(get_settings().database_url.get_secret_value())
    try:
        async with create_session_factory(engine)() as session, session.begin():
            job_id, created = await create_job(
                session,
                id_range,
                chunk_size=args.chunk_size,
                name=args.name,
                status=JobStatus(args.status),
                first_chunks=args.first_chunks,
            )
    except ChunkingError as exc:
        logger.error("create_job: %s", exc)
        return 2
    finally:
        await engine.dispose()
    logger.info(
        "create_job: job %s, range %s, status %s, %s chunks of %s",
        job_id,
        id_range,
        args.status,
        created,
        args.chunk_size,
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
