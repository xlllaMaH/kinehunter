"""Общие помощники работы агента: прерываемое ожидание."""

import asyncio
import contextlib
from collections.abc import Awaitable


async def until_stopped[T](work: Awaitable[T], stop: asyncio.Event) -> T | None:
    """Выполняет `work`, но прерывает его, как только выставлен `stop`.

    Возвращает результат или None, если остановили раньше. Исключения работы пробрасываются.
    Так остановка агента не ждёт паузы повторов и долгие сетевые вызовы.
    """
    task = asyncio.ensure_future(work)
    stopper = asyncio.ensure_future(stop.wait())
    try:
        done, _ = await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
        return task.result() if task in done else None
    finally:
        for pending in (task, stopper):
            if not pending.done():
                pending.cancel()
        for pending in (task, stopper):
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(pending, return_exceptions=True)
