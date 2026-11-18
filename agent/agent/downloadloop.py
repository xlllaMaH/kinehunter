"""Цикл скачивания: берёт видео из очереди и качает по одному, пока агента не остановят.

Запускается несколько таких циклов (`DOWNLOAD_WORKERS`). Каждая задача завершается своим итогом
и не роняет цикл. Видео, которое не удалось скачать или отчитаться, снова можно ставить в очередь
(`forget`); следующий проход блока или перезапуск агента поставят его заново.
"""

import asyncio
import logging
from collections.abc import Callable

from shared.protocol import ActiveDownload

from agent import metrics
from agent.downloader import DownloadContext, DownloadOutcome, process_download
from agent.downloadq import DownloadQueue

logger = logging.getLogger("agent.download")


async def download_loop(
    ctx: DownloadContext,
    queue: DownloadQueue,
    on_completed: Callable[[int], object] | None = None,
) -> None:
    while not ctx.stop.is_set():
        getter = asyncio.ensure_future(queue.get())
        stopper = asyncio.ensure_future(ctx.stop.wait())
        try:
            await asyncio.wait({getter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopper.cancel()
            if not getter.done():
                getter.cancel()
        if not getter.done() or getter.cancelled():
            return  # остановка: ничего не взято
        job = getter.result()
        try:
            outcome = await process_download(ctx, job)
        except Exception as exc:  # неожиданная ошибка не должна убить цикл
            logger.exception("download %d crashed: %s", job.external_id, type(exc).__name__)
            outcome = DownloadOutcome.FAILED
        finally:
            queue.task_done()
        metrics.DOWNLOADS.labels(outcome.value).inc()
        logger.info("download %d: %s", job.external_id, outcome.value)
        if outcome is DownloadOutcome.COMPLETED and on_completed is not None:
            on_completed(job.external_id)  # видео готово: его пора залить в хранилище
        if outcome in (DownloadOutcome.FAILED, DownloadOutcome.ABORTED, DownloadOutcome.STOPPED):
            queue.forget(job.item_id)


def active_downloads(ctx: DownloadContext) -> list[ActiveDownload]:
    """Что качается сейчас: для heartbeat (координатор видит прогресс и живость загрузок)."""
    return [ActiveDownload(item_id=i, bytes_done=n) for i, n in list(ctx.progress.items())]


__all__ = ["active_downloads", "download_loop"]
