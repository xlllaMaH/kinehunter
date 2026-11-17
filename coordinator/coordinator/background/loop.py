"""Общий цикл фоновых задач координатора: reaper (5.12), producer (5.16)."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress

logger = logging.getLogger("coordinator.background")


async def run_periodically(
    name: str,
    step: Callable[[], Awaitable[None]],
    *,
    interval_s: float,
    startup_grace_s: float,
    stop: asyncio.Event,
) -> None:
    """Вызывает `step` каждые `interval_s` секунд, пока не сработает `stop`.

    Первый вызов откладывается на `startup_grace_s`. Сбой одного шага пишется в лог и не роняет
    цикл. Остановка прерывает ожидание сразу, а не после очередной паузы.
    """
    logger.info("%s started: every %g s, first pass in %g s", name, interval_s, startup_grace_s)
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=startup_grace_s)
    while not stop.is_set():
        try:
            await step()
        except Exception:
            logger.exception("%s pass failed", name)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
    logger.info("%s stopped", name)
