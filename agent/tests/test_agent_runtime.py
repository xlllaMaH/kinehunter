import asyncio

import pytest
from agent.runtime import until_stopped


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
