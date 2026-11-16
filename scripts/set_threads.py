"""ВРЕМЕННО (этап 5): сменить число потоков агента прямо в БД. Заменяется `PATCH /api/workers/{id}`
после логина и ролей (6.18).

    make threads ARGS="worker-02 8"

Агент узнаёт новое число из ответа на ближайший heartbeat; общий лимит запросов пересчитывается
между агентами по потокам.
"""

import asyncio
import logging
import sys

from coordinator.config import get_settings
from coordinator.db.repo import events, workers
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.enums import OperationResult

logger = logging.getLogger("set_threads")


async def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(argv) != 2 or not argv[1].isdigit():
        logger.error("usage: set_threads.py <worker name> <threads>")
        return 2
    name, threads = argv[0], int(argv[1])

    engine = create_engine(get_settings().database_url.get_secret_value())
    try:
        async with create_session_factory(engine)() as session, session.begin():
            worker = await workers.get_by_name(session, name)
            if worker is None:
                logger.error("set_threads: no worker named %s", name)
                return 2
            try:
                previous = await workers.set_threads(session, worker.id, threads)
            except ValueError as exc:
                logger.error("set_threads: %s", exc)
                return 2
            await events.record(
                session,
                operation="worker_threads_changed",
                result=OperationResult.SUCCESS,
                worker_id=worker.id,
                message=f"{name}: threads {previous} -> {threads}",
            )
    finally:
        await engine.dispose()
    logger.info("set_threads: %s threads %s -> %s", name, previous, threads)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
