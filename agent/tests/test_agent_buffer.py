import asyncio
import random

import pytest
from agent.buffer import MAX_PER_CALL, ChunkLostError, ResultBuffer
from agent.client import ConflictError, TransientError, UnauthorizedError
from shared.protocol import ItemResult, ProgressResponse
from shared.statuses import ItemStatus


def result(external_id: int, status: ItemStatus = ItemStatus.NOT_FOUND) -> ItemResult:
    return ItemResult(external_id=external_id, status=status, http_status=404)


class FakeClient:
    """Принимает progress: пишет вызовы, может падать по сценарию."""

    def __init__(self, *errors: Exception | None) -> None:
        self.errors = list(errors)
        self.calls: list[tuple[int, list[int], int]] = []
        self.called = asyncio.Event()  # выставляется при каждом вызове progress

    async def progress(
        self, chunk_id: int, results: list[ItemResult], next_id: int
    ) -> ProgressResponse:
        self.calls.append((chunk_id, [r.external_id for r in results], next_id))
        self.called.set()
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        return ProgressResponse()


def buffer_for(client: FakeClient, start: int = 0, end: int = 99, **kwargs: object) -> ResultBuffer:
    return ResultBuffer(client, 7, end=end, next_id=start, **kwargs)  # type: ignore[arg-type]


# --- граница без дыр ------------------------------------------------------------------------


def test_the_boundary_follows_results_that_arrive_in_order() -> None:
    buf = buffer_for(FakeClient())
    for i in range(5):
        buf.add(result(i))
    assert buf.next_id == 5


def test_a_gap_holds_the_boundary_back_until_it_is_filled() -> None:
    buf = buffer_for(FakeClient())
    for i in (0, 1, 3, 4, 5):  # id 2 ещё проверяется
        buf.add(result(i))
    assert buf.next_id == 2
    buf.add(result(2))
    assert buf.next_id == 6  # дыра закрыта: граница перескочила через уже готовые


def test_the_boundary_is_right_for_any_arrival_order() -> None:
    rng = random.Random(7)
    for _ in range(50):
        ids = list(range(40))
        rng.shuffle(ids)
        buf = buffer_for(FakeClient(), end=39)
        seen: set[int] = set()
        for i in ids:
            buf.add(result(i))
            seen.add(i)
            expected = 0
            while expected in seen:
                expected += 1
            assert buf.next_id == expected
        assert buf.complete and buf.next_id == 40


def test_a_resumed_block_starts_from_its_saved_position() -> None:
    buf = buffer_for(FakeClient(), start=300, end=399)
    buf.add(result(300))
    buf.add(result(301))
    assert buf.next_id == 302 and not buf.complete


def test_the_same_id_twice_does_not_confuse_the_boundary() -> None:
    buf = buffer_for(FakeClient())
    buf.add(result(0))
    buf.add(result(0, ItemStatus.FOUND))
    buf.add(result(1))
    assert buf.next_id == 2
    assert buf.pending == 2  # по одному результату на id: позднейший


def test_the_block_is_complete_only_when_the_last_id_is_done() -> None:
    buf = buffer_for(FakeClient(), end=2)
    buf.add(result(0))
    buf.add(result(2))
    assert not buf.complete
    buf.add(result(1))
    assert buf.complete and buf.next_id == 3


# --- отправка -------------------------------------------------------------------------------


async def test_flush_sends_the_results_with_the_boundary_and_clears_the_buffer() -> None:
    client = FakeClient()
    buf = buffer_for(client)
    for i in range(3):
        buf.add(result(i))
    assert await buf.flush() is True
    assert client.calls == [(7, [0, 1, 2], 3)]
    assert buf.pending == 0


async def test_item_ids_from_the_answer_go_to_the_callback_after_each_delivered_batch() -> None:
    class Answering(FakeClient):
        async def progress(
            self, chunk_id: int, results: list[ItemResult], next_id: int
        ) -> ProgressResponse:
            await super().progress(chunk_id, results, next_id)
            return ProgressResponse(item_ids={r.external_id: r.external_id + 1000 for r in results})

    seen: list[tuple[list[int], dict[int, int]]] = []

    async def on_found(batch: list[ItemResult], item_ids: dict[int, int]) -> None:
        seen.append(([r.external_id for r in batch], item_ids))

    buf = buffer_for(Answering(), on_found=on_found)
    buf.add(result(0, ItemStatus.FOUND))
    await buf.flush()
    assert seen == [([0], {0: 1000})]


async def test_flush_with_nothing_new_sends_nothing() -> None:
    client = FakeClient()
    buf = buffer_for(client)
    assert await buf.flush() is True
    buf.add(result(0))
    await buf.flush()
    await buf.flush()
    assert len(client.calls) == 1


async def test_results_right_of_the_boundary_are_sent_but_do_not_move_it() -> None:
    client = FakeClient()
    buf = buffer_for(client)
    for i in (0, 1, 5, 6):
        buf.add(result(i))
    await buf.flush()
    assert client.calls == [(7, [0, 1, 5, 6], 2)]


async def test_a_large_buffer_is_sent_in_batches_within_the_protocol_limit() -> None:
    client = FakeClient()
    buf = buffer_for(client, end=1499, flush_count=10_000)
    for i in range(1200):
        buf.add(result(i))
    await buf.flush()
    assert [len(ids) for _, ids, _ in client.calls] == [MAX_PER_CALL, MAX_PER_CALL, 200]
    assert all(next_id == 1200 for _, _, next_id in client.calls)


# --- сбои -----------------------------------------------------------------------------------


async def test_a_network_failure_keeps_the_results_for_the_next_try() -> None:
    client = FakeClient(TransientError("down"), None)
    buf = buffer_for(client)
    for i in range(4):
        buf.add(result(i))
    assert await buf.flush() is False
    assert buf.pending == 4
    buf.add(result(4))
    assert await buf.flush() is True
    assert client.calls[-1] == (7, [0, 1, 2, 3, 4], 5)
    assert buf.pending == 0


async def test_a_failure_in_the_middle_of_batches_resends_only_what_did_not_go() -> None:
    client = FakeClient(None, TransientError("down"))
    buf = buffer_for(client, end=1999, flush_count=10_000)
    for i in range(700):
        buf.add(result(i))
    assert await buf.flush() is False  # первая пачка ушла, вторая нет
    assert buf.pending == 700 - MAX_PER_CALL
    assert await buf.flush() is True
    assert [len(ids) for _, ids, _ in client.calls] == [500, 200, 200]


async def test_a_lost_block_raises_chunk_lost() -> None:
    client = FakeClient(ConflictError(409, "chunk_not_owned", "gone"))
    buf = buffer_for(client)
    buf.add(result(0))
    with pytest.raises(ChunkLostError, match="chunk_not_owned"):
        await buf.flush()


async def test_a_rejected_token_is_passed_up_for_the_agent_to_handle() -> None:
    client = FakeClient(UnauthorizedError(401, "invalid_token", "invalid token"))
    buf = buffer_for(client)
    buf.add(result(0))
    with pytest.raises(UnauthorizedError):
        await buf.flush()
    assert buf.pending == 1  # результаты не потеряны


async def test_a_result_updated_during_sending_is_not_dropped() -> None:
    first, second = result(0), result(0, ItemStatus.FOUND)

    class Slow(FakeClient):
        async def progress(self, chunk_id, results, next_id):  # type: ignore[no-untyped-def]
            buf.add(second)  # пока шла отправка, пришёл более свежий результат того же id
            return await super().progress(chunk_id, results, next_id)

    buf = buffer_for(Slow())
    buf.add(first)
    await buf.flush()
    assert buf.pending == 1  # свежий результат остался и уйдёт со следующей пачкой


async def test_flush_all_retries_until_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    client = FakeClient(TransientError("down"), TransientError("down"), None)
    buf = buffer_for(client)
    buf.add(result(0))
    await buf.flush_all()
    assert buf.pending == 0 and len(client.calls) == 3


async def test_flush_all_gives_up_after_the_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    client = FakeClient(*[TransientError("down")] * 10)
    buf = buffer_for(client)
    buf.add(result(0))
    with pytest.raises(TransientError):
        await buf.flush_all(attempts=3)
    assert buf.pending == 1


# --- фоновая отправка -----------------------------------------------------------------------


async def test_the_background_sender_flushes_when_the_buffer_fills_up() -> None:
    client = FakeClient()
    buf = buffer_for(client, flush_count=10, flush_seconds=60.0)
    finished = asyncio.Event()
    task = asyncio.create_task(buf.run(finished))
    await asyncio.sleep(0.02)
    for i in range(10):
        buf.add(result(i))
    await asyncio.sleep(0.1)
    assert client.calls == [(7, list(range(10)), 10)]  # не ждали 60 секунд
    finished.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_the_background_sender_flushes_on_a_timer_too() -> None:
    client = FakeClient()
    buf = buffer_for(client, flush_count=1000, flush_seconds=0.05)
    finished = asyncio.Event()
    task = asyncio.create_task(buf.run(finished))
    buf.add(result(0))
    async with asyncio.timeout(2):
        while not client.calls:
            await client.called.wait()
            client.called.clear()
    assert client.calls == [(7, [0], 1)]
    finished.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_the_background_sender_stops_with_the_finished_flag() -> None:
    buf = buffer_for(FakeClient(), flush_seconds=0.02)
    finished = asyncio.Event()
    finished.set()
    await asyncio.wait_for(buf.run(finished), timeout=1)


async def test_a_lost_block_surfaces_from_the_background_sender() -> None:
    client = FakeClient(ConflictError(409, "chunk_not_owned", "gone"))
    buf = buffer_for(client, flush_count=1, flush_seconds=0.02)
    task = asyncio.create_task(buf.run(asyncio.Event()))
    buf.add(result(0))
    with pytest.raises(ChunkLostError):
        await asyncio.wait_for(task, timeout=2)
