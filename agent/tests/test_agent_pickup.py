import asyncio

import pytest
from agent.client import CoordinatorError, TransientError, UnauthorizedError
from agent.downloadq import DownloadJob, DownloadQueue
from agent.pickup import pickup_loop, pickup_once
from shared.protocol import QueuedDownload, QueuedDownloadsResponse


def listed(*ids: int) -> QueuedDownloadsResponse:
    return QueuedDownloadsResponse(
        items=[
            QueuedDownload(
                item_id=i, external_id=i + 1000, manifest_url=f"http://mock:8001/{i}/m.m3u8"
            )
            for i in ids
        ]
    )


class FakeClient:
    """Координатор-двойник: отвечает по списку (ответ или исключение) и пишет, о чём спросили."""

    def __init__(self, *answers: QueuedDownloadsResponse | Exception) -> None:
        self.answers = list(answers)
        self.asked: list[int] = []

    async def queued_downloads(self, limit: int) -> QueuedDownloadsResponse:
        self.asked.append(limit)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def drain(queue: DownloadQueue) -> list[DownloadJob]:
    jobs = []
    while len(queue):
        jobs.append(await queue.get())
        queue.task_done()
    return jobs


# --- один запрос ----------------------------------------------------------------------------


async def test_what_the_coordinator_gives_goes_into_the_queue_with_the_url_and_title() -> None:
    queue = DownloadQueue()
    response = QueuedDownloadsResponse(
        items=[
            QueuedDownload(item_id=4, external_id=77, manifest_url="http://x/77", title="Lost one")
        ]
    )
    added = await pickup_once(FakeClient(response), queue, free_slots=3)  # type: ignore[arg-type]
    assert added == 1
    assert await drain(queue) == [DownloadJob(4, 77, "http://x/77", "Lost one")]


async def test_it_asks_for_no_more_than_the_free_slots() -> None:
    client = FakeClient(listed())
    await pickup_once(client, DownloadQueue(), free_slots=2)  # type: ignore[arg-type]
    assert client.asked == [2]


async def test_no_free_slots_means_no_question_at_all() -> None:
    client = FakeClient(listed(1))
    assert await pickup_once(client, DownloadQueue(), free_slots=0) == 0  # type: ignore[arg-type]
    assert client.asked == []


async def test_an_item_already_seen_is_not_queued_twice() -> None:
    queue = DownloadQueue()
    client = FakeClient(listed(1, 2))
    assert await pickup_once(client, queue, free_slots=5) == 2  # type: ignore[arg-type]
    assert await pickup_once(client, queue, free_slots=5) == 0  # type: ignore[arg-type]
    assert len(queue) == 2


async def test_a_forgotten_item_can_be_picked_up_again() -> None:
    queue = DownloadQueue()
    client = FakeClient(listed(9))
    await pickup_once(client, queue, free_slots=1)  # type: ignore[arg-type]
    await drain(queue)
    queue.forget(9)  # скачивание не удалось
    assert await pickup_once(client, queue, free_slots=1) == 1  # type: ignore[arg-type]


# --- цикл -----------------------------------------------------------------------------------


async def run_loop(
    client: FakeClient,
    queue: DownloadQueue,
    *,
    workers: int = 2,
    active: int = 0,
    seconds: float = 0.2,
) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(
        pickup_loop(
            client,  # type: ignore[arg-type]
            queue,
            stop,
            workers=workers,
            active=lambda: active,
            interval_s=0.02,
        )
    )
    await asyncio.sleep(seconds)
    stop.set()
    await asyncio.wait_for(task, timeout=2)


async def test_an_idle_agent_asks_again_and_again_while_there_is_nothing() -> None:
    client = FakeClient(listed())
    await run_loop(client, DownloadQueue(), workers=2)
    assert len(client.asked) >= 3
    assert set(client.asked) == {2}  # по числу свободных скачивающих циклов


async def test_what_it_gets_goes_to_the_queue_and_it_waits_until_that_is_taken() -> None:
    queue = DownloadQueue()
    client = FakeClient(listed(1))
    await run_loop(client, queue, workers=2)
    assert client.asked == [2]  # очередь не пуста: больше не спрашивает
    assert [j.item_id for j in await drain(queue)] == [1]


async def test_a_busy_agent_does_not_ask() -> None:
    client = FakeClient(listed(1))
    await run_loop(client, DownloadQueue(), workers=2, active=2)  # все циклы заняты
    assert client.asked == []


async def test_an_agent_with_a_waiting_queue_does_not_ask() -> None:
    queue = DownloadQueue()
    await queue.put(DownloadJob(1, 1, "http://x/1"))
    client = FakeClient(listed(2))
    await run_loop(client, queue)
    assert client.asked == []


async def test_the_question_is_sized_by_the_free_loops() -> None:
    client = FakeClient(listed())
    await run_loop(client, DownloadQueue(), workers=3, active=1)
    assert set(client.asked) == {2}


@pytest.mark.parametrize(
    "failure",
    [
        TransientError("down"),
        CoordinatorError(500, "boom", "no way"),
        UnauthorizedError(401, "bad_token", "go register"),
    ],
)
async def test_a_failing_coordinator_does_not_kill_the_loop(failure: Exception) -> None:
    queue = DownloadQueue()
    client = FakeClient(failure, failure, listed(5))
    await run_loop(client, queue)
    assert [j.item_id for j in await drain(queue)] == [5]  # после сбоев всё же дошло


async def test_stopping_ends_the_loop_even_in_a_long_wait() -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(
        pickup_loop(
            FakeClient(listed()),  # type: ignore[arg-type]
            DownloadQueue(),
            stop,
            workers=1,
            active=lambda: 0,
            interval_s=3600,
        )
    )
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=1)
