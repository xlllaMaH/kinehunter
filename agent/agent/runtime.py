"""Общие помощники работы агента: прерываемое ожидание и изменяемый предел параллельности."""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable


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


class AdjustableLimit:
    """Ограничитель числа одновременных дел, предел которого можно менять на ходу (5.23).

    Как `asyncio.Semaphore`, но предел берётся из `get_limit` при каждой попытке занять место,
    поэтому новое число потоков от координатора действует сразу, без перезапуска агента и без
    ожидания следующего блока. Предел вырос: ожидающий входит в течение `POLL_S`. Предел упал:
    уже идущие дела доделываются, новые ждут, пока их станет меньше нового предела. Меньше
    одного предел не бывает.
    """

    POLL_S = 0.2

    def __init__(self, get_limit: Callable[[], int]) -> None:
        self._get_limit = get_limit
        self._active = 0
        self._changed = asyncio.Event()

    @property
    def active(self) -> int:
        return self._active

    def limit(self) -> int:
        return max(1, self._get_limit())

    async def acquire(self) -> None:
        # между проверкой и увеличением нет await, поэтому в одном цикле событий гонки нет
        while self._active >= self.limit():
            self._changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), timeout=self.POLL_S)
        self._active += 1

    def release(self) -> None:
        self._active -= 1
        self._changed.set()
