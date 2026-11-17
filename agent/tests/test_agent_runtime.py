import asyncio

import pytest
from agent.runtime import AdjustableLimit, until_stopped


async def test_the_result_is_returned_when_the_work_finishes_first() -> None:
    async def work() -> int:
        await asyncio.sleep(0.01)
        return 42

    assert await until_stopped(work(), asyncio.Event()) == 42


async def test_the_work_is_cancelled_when_the_stop_comes_first() -> None:
    cancelled = asyncio.Event()

    async def work() -> int:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return 1

    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.02, stop.set)
    assert await asyncio.wait_for(until_stopped(work(), stop), timeout=2) is None
    assert cancelled.is_set()


async def test_an_already_set_stop_returns_none_quickly() -> None:
    async def work() -> int:
        await asyncio.sleep(10)
        return 1

    stop = asyncio.Event()
    stop.set()
    assert await asyncio.wait_for(until_stopped(work(), stop), timeout=2) is None


async def test_exceptions_of_the_work_are_propagated() -> None:
    async def work() -> int:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await until_stopped(work(), asyncio.Event())


async def test_no_task_is_left_running_after_the_call() -> None:
    before = len(asyncio.all_tasks())

    async def work() -> None:
        await asyncio.sleep(10)

    stop = asyncio.Event()
    stop.set()
    await until_stopped(work(), stop)
    await asyncio.sleep(0)
    assert len(asyncio.all_tasks()) == before


async def test_a_cancelled_caller_cancels_the_work_too() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def work() -> None:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    outer = asyncio.create_task(until_stopped(work(), asyncio.Event()))
    await started.wait()
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert cancelled.is_set()


# --- изменяемый предел (5.23) ---------------------------------------------------------------


async def hold(limit: AdjustableLimit, entered: list[int], gate: asyncio.Event, n: int) -> None:
    await limit.acquire()
    entered.append(n)
    try:
        await gate.wait()
    finally:
        limit.release()


async def test_no_more_than_the_limit_run_at_once() -> None:
    limit = AdjustableLimit(lambda: 3)
    entered: list[int] = []
    gate = asyncio.Event()
    tasks = [asyncio.create_task(hold(limit, entered, gate, n)) for n in range(8)]
    await asyncio.sleep(0.05)
    assert len(entered) == 3 and limit.active == 3
    gate.set()
    await asyncio.gather(*tasks)
    assert sorted(entered) == list(range(8))
    assert limit.active == 0


async def test_a_raised_limit_lets_waiting_work_in_without_any_release() -> None:
    value = [2]
    limit = AdjustableLimit(lambda: value[0])
    entered: list[int] = []
    gate = asyncio.Event()
    tasks = [asyncio.create_task(hold(limit, entered, gate, n)) for n in range(6)]
    await asyncio.sleep(0.05)
    assert len(entered) == 2
    value[0] = 5
    await asyncio.sleep(AdjustableLimit.POLL_S * 3)  # ждущие замечают новый предел сами
    assert len(entered) == 5
    gate.set()
    await asyncio.gather(*tasks)


async def test_a_lowered_limit_lets_the_running_finish_and_holds_new_ones() -> None:
    value = [4]
    limit = AdjustableLimit(lambda: value[0])
    entered: list[int] = []
    gate = asyncio.Event()
    first = [asyncio.create_task(hold(limit, entered, gate, n)) for n in range(4)]
    await asyncio.sleep(0.05)
    assert limit.active == 4
    value[0] = 1
    extra = asyncio.create_task(hold(limit, entered, gate, 99))
    await asyncio.sleep(AdjustableLimit.POLL_S * 2)
    assert 99 not in entered  # новое дело ждёт: идущих всё ещё больше предела
    gate.set()
    await asyncio.gather(*first, extra)
    assert 99 in entered  # когда идущие закончились, оно вошло


async def test_the_limit_never_falls_below_one() -> None:
    limit = AdjustableLimit(lambda: 0)
    assert limit.limit() == 1
    await asyncio.wait_for(limit.acquire(), timeout=1)
    limit.release()
    assert AdjustableLimit(lambda: -5).limit() == 1


async def test_a_release_wakes_the_waiter_at_once() -> None:
    limit = AdjustableLimit(lambda: 1)
    await limit.acquire()
    waiter = asyncio.create_task(limit.acquire())
    await asyncio.sleep(0.01)
    assert not waiter.done()
    limit.release()
    await asyncio.wait_for(waiter, timeout=AdjustableLimit.POLL_S / 2)  # быстрее, чем опрос
