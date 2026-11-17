import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from agent.blockproc import BlockOutcome
from agent.client import CoordinatorError, TransientError, UnauthorizedError
from agent.heartbeat import AgentState
from agent.worker import (
    AFTER_BLOCK_PAUSE_S,
    ERROR_PAUSE_S,
    LOW_DISK_POLL_S,
    PAUSED_POLL_S,
    work_loop,
)
from shared.protocol import ChunkLease, LeaseResponse, OkResponse


def lease_chunk(chunk_id: int = 1) -> LeaseResponse:
    return LeaseResponse(
        chunk=ChunkLease(
            chunk_id=chunk_id,
            start=0,
            end=9,
            next_id=0,
            lease_until=datetime(2030, 1, 1, tzinfo=UTC),
        )
    )


def wait(seconds: float = 3.0) -> LeaseResponse:
    return LeaseResponse(wait_s=seconds)


class FakeClient:
    """lease по списку (ответ или исключение); после списка просит ждать. Пишет fail."""

    def __init__(self, *answers: LeaseResponse | Exception, stop: asyncio.Event) -> None:
        self.answers = list(answers)
        self.stop = stop
        self.lease_calls = 0
        self.failed: list[tuple[int, str]] = []

    async def lease(self) -> LeaseResponse:
        self.lease_calls += 1
        if not self.answers:
            self.stop.set()  # сценарий кончился: останавливаем цикл
            return wait()
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def fail(self, chunk_id: int, reason: str, *, cancelled: bool = False) -> OkResponse:
        self.failed.append((chunk_id, reason))
        self.cancelled_flags = [*getattr(self, "cancelled_flags", []), cancelled]
        return OkResponse()


class Setup:
    def __init__(
        self, *answers: LeaseResponse | Exception, state: AgentState | None = None
    ) -> None:
        self.stop = asyncio.Event()
        self.client = FakeClient(*answers, stop=self.stop)
        self.state = state or AgentState(threads=4)
        self.pauses: list[float] = []
        self.processed: list[int] = []
        self.outcomes: list[BlockOutcome | Exception] = []

    async def pause(self, stop: asyncio.Event, seconds: float) -> bool:
        self.pauses.append(seconds)
        await asyncio.sleep(0)
        return stop.is_set()

    async def process(self, ctx: object, chunk: ChunkLease) -> BlockOutcome:
        self.processed.append(chunk.chunk_id)
        outcome = self.outcomes.pop(0) if self.outcomes else BlockOutcome.COMPLETED
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def run(self) -> None:
        ctx = SimpleNamespace()
        await asyncio.wait_for(
            work_loop(
                self.client,  # type: ignore[arg-type]
                ctx,  # type: ignore[arg-type]
                self.state,
                self.stop,
                process=self.process,  # type: ignore[arg-type]
                pause=self.pause,
            ),
            timeout=5,
        )


async def test_blocks_are_taken_and_processed_one_after_another() -> None:
    s = Setup(lease_chunk(1), lease_chunk(2), lease_chunk(3))
    await s.run()
    assert s.processed == [1, 2, 3]
    assert s.pauses == [3.0]  # после успешных блоков пауз нет, только финальное «подожди»


async def test_an_empty_queue_makes_the_agent_wait_as_long_as_asked() -> None:
    s = Setup(wait(7.5), wait(2.0))
    await s.run()
    assert s.processed == []
    assert s.pauses[:2] == [7.5, 2.0]


async def test_a_wait_without_a_time_still_pauses() -> None:
    s = Setup(LeaseResponse(chunk=None, wait_s=0.5))
    await s.run()
    assert s.pauses and s.pauses[0] == 0.5


async def test_a_paused_agent_does_not_ask_for_blocks() -> None:
    state = AgentState(threads=4, paused=True)
    s = Setup(lease_chunk(1), state=state)

    async def lift_after_two_polls(stop: asyncio.Event, seconds: float) -> bool:
        s.pauses.append(seconds)
        if len(s.pauses) == 2:
            state.paused = False
        await asyncio.sleep(0)
        return stop.is_set()

    s.pause = lift_after_two_polls  # type: ignore[method-assign]
    await s.run()
    assert s.pauses[:2] == [PAUSED_POLL_S, PAUSED_POLL_S]
    assert s.processed == [1]  # блок взят только после снятия паузы


async def test_an_already_stopped_agent_does_nothing() -> None:
    s = Setup(lease_chunk(1))
    s.stop.set()
    await s.run()
    assert s.client.lease_calls == 0 and s.processed == []


# --- сбои lease -----------------------------------------------------------------------------


async def test_an_unavailable_coordinator_is_waited_out() -> None:
    s = Setup(TransientError("down"), TransientError("down"), lease_chunk(1))
    await s.run()
    assert s.processed == [1]
    assert s.pauses[:2] == [ERROR_PAUSE_S, ERROR_PAUSE_S]


async def test_a_rejected_token_waits_for_the_heartbeat_to_register_again() -> None:
    s = Setup(UnauthorizedError(401, "invalid_token", "invalid token"), lease_chunk(1))
    await s.run()
    assert s.processed == [1]
    assert s.pauses[0] == PAUSED_POLL_S


async def test_another_coordinator_error_is_waited_out_too() -> None:
    s = Setup(CoordinatorError(500, "boom", "internal"), lease_chunk(1))
    await s.run()
    assert s.processed == [1] and s.pauses[0] == ERROR_PAUSE_S


# --- исходы блока ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "outcome", [BlockOutcome.LOST, BlockOutcome.ABORTED, BlockOutcome.CANCELLED]
)
async def test_a_lost_aborted_or_cancelled_block_is_followed_by_a_short_pause(
    outcome: BlockOutcome,
) -> None:
    s = Setup(lease_chunk(1), lease_chunk(2))
    s.outcomes = [outcome]
    await s.run()
    assert s.processed == [1, 2]
    assert s.pauses[0] == AFTER_BLOCK_PAUSE_S


@pytest.mark.parametrize("outcome", [BlockOutcome.COMPLETED, BlockOutcome.STOPPED])
async def test_a_completed_or_stopped_block_needs_no_pause(outcome: BlockOutcome) -> None:
    s = Setup(lease_chunk(1), lease_chunk(2))
    s.outcomes = [outcome]
    await s.run()
    assert s.pauses[0] == 3.0  # сразу следующий блок, пауза только финальная


async def test_an_unexpected_error_hands_the_block_back_and_the_loop_survives() -> None:
    s = Setup(lease_chunk(1), lease_chunk(2))
    s.outcomes = [RuntimeError("secret-path/to/thing is broken")]
    await s.run()
    assert s.processed == [1, 2]
    assert s.client.failed == [(1, "agent error: RuntimeError")]  # текст ошибки в причину не идёт
    assert s.pauses[0] == ERROR_PAUSE_S


async def test_a_failing_hand_back_does_not_kill_the_loop() -> None:
    s = Setup(lease_chunk(1), lease_chunk(2))
    s.outcomes = [RuntimeError("boom")]

    async def broken_fail(chunk_id: int, reason: str) -> OkResponse:
        raise TransientError("down")

    s.client.fail = broken_fail  # type: ignore[method-assign]
    await s.run()
    assert s.processed == [1, 2]


async def test_a_stop_during_a_pause_ends_the_loop() -> None:
    s = Setup(wait(60.0))

    async def stopping_pause(stop: asyncio.Event, seconds: float) -> bool:
        s.pauses.append(seconds)
        stop.set()
        return True

    s.pause = stopping_pause  # type: ignore[method-assign]
    await s.run()
    assert s.client.lease_calls == 1


# --- мало места на диске (5.22) -------------------------------------------------------------


class Disk:
    """Диск-двойник: по списку отвечает, мало ли места."""

    def __init__(self, *answers: bool) -> None:
        self.answers = list(answers)
        self.calls = 0

    async def is_low(self) -> bool:
        self.calls += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


async def run_with_disk(s: Setup, disk: Disk) -> None:
    ctx = SimpleNamespace()
    await asyncio.wait_for(
        work_loop(
            s.client,  # type: ignore[arg-type]
            ctx,  # type: ignore[arg-type]
            s.state,
            s.stop,
            process=s.process,  # type: ignore[arg-type]
            pause=s.pause,
            disk_is_low=disk.is_low,
        ),
        timeout=5,
    )


async def test_with_little_space_no_block_is_asked_for() -> None:
    s = Setup(lease_chunk(1))
    stop_after = {"n": 0}
    disk = Disk(True)
    original = s.pause

    async def counting_pause(stop: asyncio.Event, seconds: float) -> bool:
        stop_after["n"] += 1
        if stop_after["n"] >= 3:
            stop.set()
        return await original(stop, seconds)

    s.pause = counting_pause  # type: ignore[method-assign]
    await run_with_disk(s, disk)
    assert s.client.lease_calls == 0  # к координатору за блоком не ходили
    assert s.processed == []
    assert disk.calls >= 3
    assert all(p == LOW_DISK_POLL_S for p in s.pauses)


async def test_when_the_space_is_freed_the_agent_takes_blocks_again() -> None:
    s = Setup(lease_chunk(1), lease_chunk(2))
    await run_with_disk(s, Disk(True, True, False))
    assert s.processed == [1, 2]
    assert s.pauses[:2] == [LOW_DISK_POLL_S, LOW_DISK_POLL_S]


async def test_the_low_space_is_logged_once_per_episode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    s = Setup(lease_chunk(1))
    with caplog.at_level("INFO", logger="agent.worker"):
        await run_with_disk(s, Disk(True, True, True, False))
    warnings = [r for r in caplog.records if "not enough free disk space" in r.getMessage()]
    assert len(warnings) == 1
    assert any("back to normal" in r.getMessage() for r in caplog.records)


async def test_a_block_in_work_is_not_interrupted_by_low_space() -> None:
    """Проверка места стоит перед новым блоком: идущий блок она не трогает."""
    s = Setup(lease_chunk(1))
    original = s.pause

    async def stop_on_low_space(stop: asyncio.Event, seconds: float) -> bool:
        stop.set()  # дошли до паузы «мало места»: блок уже обработан, можно заканчивать
        return await original(stop, seconds)

    s.pause = stop_on_low_space  # type: ignore[method-assign]
    await run_with_disk(s, Disk(False, True))
    assert s.processed == [1]


async def test_without_a_disk_check_the_loop_works_as_before() -> None:
    s = Setup(lease_chunk(1))
    await s.run()
    assert s.processed == [1]
