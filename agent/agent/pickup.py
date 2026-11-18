"""Подбор брошенных загрузок: агент без дела просит у координатора видео без хозяина (5.16a).

Видео оказывается без хозяина, когда агент, который его нашёл или начал качать, упал или пропал:
reaper возвращает такую загрузку в `download_queued`. Свободный агент время от времени спрашивает
координатора, нет ли таких, и ставит их в свою очередь; дальше обычный путь: claim, скачивание,
done. Если видео получили двое, `claim` пропустит только одного.
"""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress

from agent.client import CoordinatorClient, CoordinatorError, TransientError
from agent.downloadq import DownloadJob, DownloadQueue

logger = logging.getLogger("agent.pickup")


async def pickup_once(client: CoordinatorClient, queue: DownloadQueue, *, free_slots: int) -> int:
    """Просит у координатора до `free_slots` видео и ставит в очередь. Возвращает, сколько новых."""
    if free_slots < 1:
        return 0
    response = await client.queued_downloads(free_slots)
    added = 0
    for item in response.items:
        job = DownloadJob(
            item.item_id, item.external_id, item.manifest_url, item.title, item.poster_url
        )
        if await queue.put(job):
            added += 1
    return added


async def pickup_loop(
    client: CoordinatorClient,
    queue: DownloadQueue,
    stop: asyncio.Event,
    *,
    workers: int,
    active: Callable[[], int],
    interval_s: float,
) -> None:
    """Каждые `interval_s` секунд, если есть свободные скачивающие циклы и очередь пуста."""
    while not stop.is_set():
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
        if stop.is_set():
            return
        # свободный агент: очередь пуста, и качается меньше, чем есть циклов скачивания
        free = workers - active()
        if len(queue) > 0 or free < 1:
            continue
        try:
            added = await pickup_once(client, queue, free_slots=free)
        except (CoordinatorError, TransientError) as exc:
            # не критично: координатор недоступен или отказал, спросим в следующий раз
            logger.warning("pickup: cannot ask for queued downloads: %s", type(exc).__name__)
            continue
        if added:
            logger.info("pickup: took %d abandoned download(s)", added)
