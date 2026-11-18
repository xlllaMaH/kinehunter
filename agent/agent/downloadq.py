"""Очередь загрузки: найденные видео ждут здесь, пока их заберёт скачивающий цикл.

Очередь ограничена своим лимитом, отдельным от числа проверок: когда она полна, `put` ждёт, а
вместе с ним притормаживает отправка результатов блока (проверки не обгоняют скачивание
бесконечно, память не растёт). Одно видео ставится в очередь один раз за жизнь процесса: повтор
пачки или блока после перезапуска не плодит копии (координатор всё равно не выдаст второй claim).
"""

import asyncio
from dataclasses import dataclass

DEFAULT_QUEUE_LIMIT = 200


@dataclass(frozen=True)
class DownloadJob:
    item_id: int  # id строки в БД: по нему идут claim и done
    external_id: int  # номер видео: по нему строится путь на диске
    manifest_url: str  # адрес мастер-плейлиста HLS
    title: str | None = None
    poster_url: str | None = None  # постер страницы (11.16): станет превью


class DownloadQueue:
    def __init__(self, limit: int = DEFAULT_QUEUE_LIMIT) -> None:
        if limit < 1:
            raise ValueError("the queue limit must be positive")
        self._queue: asyncio.Queue[DownloadJob] = asyncio.Queue(maxsize=limit)
        self._seen: set[int] = set()

    def __len__(self) -> int:
        return self._queue.qsize()

    async def put(self, job: DownloadJob) -> bool:
        """Ставит видео в очередь; ждёт, пока есть место. False, если оно уже стояло в очереди."""
        if job.item_id in self._seen:
            return False
        self._seen.add(job.item_id)
        try:
            await self._queue.put(job)
        except BaseException:
            self._seen.discard(job.item_id)  # не встало (отмена): позже можно поставить снова
            raise
        return True

    async def get(self) -> DownloadJob:
        return await self._queue.get()

    def task_done(self) -> None:
        self._queue.task_done()

    def forget(self, item_id: int) -> None:
        """Видео можно поставить снова (например, скачивание закончилось сбоем)."""
        self._seen.discard(item_id)

    async def join(self) -> None:
        await self._queue.join()


__all__ = ["DEFAULT_QUEUE_LIMIT", "DownloadJob", "DownloadQueue"]
