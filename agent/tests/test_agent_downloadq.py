import asyncio

import pytest
from agent.downloadq import DownloadJob, DownloadQueue


def job(item_id: int) -> DownloadJob:
    return DownloadJob(item_id, item_id + 100, f"http://mock/{item_id}/master.m3u8")


async def test_jobs_come_out_in_the_order_they_went_in() -> None:
    queue = DownloadQueue(5)
    for i in (1, 2, 3):
        assert await queue.put(job(i)) is True
    assert [(await queue.get()).item_id for _ in range(3)] == [1, 2, 3]


async def test_the_same_item_is_queued_once() -> None:
    queue = DownloadQueue(5)
    assert await queue.put(job(1)) is True
    assert await queue.put(job(1)) is False
    assert len(queue) == 1


async def test_a_full_queue_makes_put_wait_until_there_is_room() -> None:
    queue = DownloadQueue(1)
    await queue.put(job(1))
    waiting = asyncio.create_task(queue.put(job(2)))
    await asyncio.sleep(0)
    assert not waiting.done()
    await queue.get()
    assert await asyncio.wait_for(waiting, 1) is True


async def test_a_cancelled_put_leaves_the_item_free_to_queue_again() -> None:
    queue = DownloadQueue(1)
    await queue.put(job(1))
    waiting = asyncio.create_task(queue.put(job(2)))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await queue.get()
    assert await queue.put(job(2)) is True


async def test_forget_allows_queueing_the_item_again() -> None:
    queue = DownloadQueue(5)
    await queue.put(job(1))
    await queue.get()
    queue.forget(1)
    assert await queue.put(job(1)) is True


def test_the_limit_must_be_positive() -> None:
    with pytest.raises(ValueError):
        DownloadQueue(0)
