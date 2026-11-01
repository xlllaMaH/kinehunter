import asyncio
from pathlib import Path

import httpx
from agent.downloader import DownloadContext, DownloadOutcome
from agent.downloadloop import active_downloads, download_loop
from agent.downloadq import DownloadJob, DownloadQueue
from agent.ratelimit import RateLimiter
from agent.target import TargetClient
from shared.protocol import ActiveDownload

from agent import downloadloop


def make_ctx(tmp_path: Path) -> DownloadContext:
    limiter = RateLimiter(lambda: 1000.0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    return DownloadContext(
        client=None,  # type: ignore[arg-type]
        target=TargetClient(http, limiter=limiter),
        limiter=limiter,
        storage=tmp_path,
        stop=asyncio.Event(),
    )


def job(item_id: int) -> DownloadJob:
    return DownloadJob(item_id, item_id + 100, f"http://mock/{item_id}/master.m3u8")


async def test_the_loop_takes_jobs_in_order_and_stops_on_the_stop_flag(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    ctx, queue, seen = make_ctx(tmp_path), DownloadQueue(5), []

    async def fake(_: DownloadContext, item: DownloadJob) -> DownloadOutcome:
        seen.append(item.item_id)
        return DownloadOutcome.COMPLETED

    monkeypatch.setattr(downloadloop, "process_download", fake)
    for i in (1, 2, 3):
        await queue.put(job(i))
    task = asyncio.create_task(download_loop(ctx, queue))
    await asyncio.wait_for(queue.join(), 2)
    assert seen == [1, 2, 3]
    ctx.stop.set()
    await asyncio.wait_for(task, 2)


async def test_an_idle_loop_stops_at_once_without_taking_anything(tmp_path: Path) -> None:
    ctx, queue = make_ctx(tmp_path), DownloadQueue(5)
    task = asyncio.create_task(download_loop(ctx, queue))
    await asyncio.sleep(0.01)
    ctx.stop.set()
    await asyncio.wait_for(task, 2)
    assert len(queue) == 0


async def test_a_crash_in_one_download_does_not_kill_the_loop_and_the_item_can_come_back(
    tmp_path: Path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    ctx, queue, seen = make_ctx(tmp_path), DownloadQueue(5), []

    async def fake(_: DownloadContext, item: DownloadJob) -> DownloadOutcome:
        seen.append(item.item_id)
        if item.item_id == 1:
            raise RuntimeError("boom")
        return DownloadOutcome.COMPLETED

    monkeypatch.setattr(downloadloop, "process_download", fake)
    await queue.put(job(1))
    await queue.put(job(2))
    task = asyncio.create_task(download_loop(ctx, queue))
    await asyncio.wait_for(queue.join(), 2)
    assert seen == [1, 2]
    assert await queue.put(job(1)) is True  # упавшее можно поставить снова
    assert await queue.put(job(2)) is False  # скачанное нет
    ctx.stop.set()
    await asyncio.wait_for(task, 2)


def test_active_downloads_reports_the_progress_of_what_is_downloading(tmp_path: Path) -> None:
    ctx = make_ctx(tmp_path)
    ctx.progress.update({4: 100, 9: 0})
    assert active_downloads(ctx) == [
        ActiveDownload(item_id=4, bytes_done=100),
        ActiveDownload(item_id=9, bytes_done=0),
    ]
