import asyncio

import httpx
import pytest
from agent.breaker import AgentStoppingError, Breaker, BreakerState
from agent.target import TargetClient, TargetUnavailableError


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.pauses: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def pause(self, stop: asyncio.Event, seconds: float) -> bool:
        """Пауза без ожидания: часы прыгают вперёд. True, если пора остановиться."""
        self.pauses.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)
        return stop.is_set()


def make(clock: Clock | None = None, **kwargs: float) -> tuple[Breaker, Clock, asyncio.Event]:
    clock = clock or Clock()
    stop = asyncio.Event()
    breaker = Breaker(stop, clock=clock, pause=clock.pause, **kwargs)  # type: ignore[arg-type]
    return breaker, clock, stop


def feed(breaker: Breaker, status: int | None, times: int) -> None:
    for _ in range(times):
        breaker.record(status)


# --- серии ----------------------------------------------------------------------------------


def test_five_429_in_a_row_stop_the_agent() -> None:
    breaker, _, _ = make()
    feed(breaker, 429, 4)
    assert breaker.state is BreakerState.CLOSED
    breaker.record(429)
    assert breaker.state is BreakerState.OPEN


def test_twenty_403_in_a_row_stop_the_agent_but_a_few_closed_videos_do_not() -> None:
    breaker, _, _ = make()
    feed(breaker, 403, 19)
    assert breaker.state is BreakerState.CLOSED
    breaker.record(403)
    assert breaker.state is BreakerState.OPEN


@pytest.mark.parametrize("breaker_status", [200, 404, 410, 301])
def test_any_other_answer_breaks_the_series(breaker_status: int) -> None:
    breaker, _, _ = make()
    feed(breaker, 429, 4)
    breaker.record(breaker_status)
    feed(breaker, 429, 4)
    assert breaker.state is BreakerState.CLOSED


def test_429_and_403_do_not_add_up_to_each_other() -> None:
    breaker, _, _ = make()
    for _ in range(10):
        feed(breaker, 429, 3)
        feed(breaker, 403, 3)
    assert breaker.state is BreakerState.CLOSED


def test_server_errors_and_network_failures_do_not_trip_it_and_do_not_reset_the_series() -> None:
    breaker, _, _ = make()
    feed(breaker, 429, 3)
    feed(breaker, 503, 5)
    breaker.record(None)
    feed(breaker, 429, 2)
    assert breaker.state is BreakerState.OPEN


# --- пауза и проба --------------------------------------------------------------------------


async def test_requests_wait_for_the_pause_then_one_probe_goes_and_success_closes_it() -> None:
    breaker, clock, _ = make(base_pause_s=60.0)
    feed(breaker, 429, 5)
    await breaker.before_request()  # ждёт паузу, затем это и есть проба
    assert clock.pauses == [60.0]
    assert breaker.state is BreakerState.PROBING
    breaker.record(200)
    assert breaker.state is BreakerState.CLOSED
    assert breaker.trips == 0
    await breaker.before_request()  # дальше работаем как обычно
    assert clock.pauses == [60.0]


async def test_a_failed_probe_doubles_the_pause_up_to_the_cap() -> None:
    breaker, clock, _ = make(base_pause_s=60.0, max_pause_s=200.0)
    feed(breaker, 429, 5)
    for _ in range(4):
        await breaker.before_request()
        breaker.record(429)  # проба снова получила отказ
    assert clock.pauses == [60.0, 120.0, 200.0, 200.0]
    await breaker.before_request()
    breaker.record(200)
    assert breaker.state is BreakerState.CLOSED
    assert breaker.trips == 0


async def test_other_requests_wait_for_the_probe_result() -> None:
    breaker, _, _ = make()
    feed(breaker, 429, 5)
    await breaker.before_request()  # проба в пути
    waiting = asyncio.create_task(breaker.before_request())
    await asyncio.sleep(0.01)
    assert not waiting.done()
    breaker.record(200)
    await asyncio.wait_for(waiting, 1)


async def test_a_network_failure_of_the_probe_gives_another_try_after_the_base_pause() -> None:
    breaker, clock, _ = make(base_pause_s=60.0)
    feed(breaker, 429, 5)
    await breaker.before_request()
    breaker.record(None)
    assert breaker.state is BreakerState.OPEN
    await breaker.before_request()
    assert clock.pauses == [60.0, 60.0]


async def test_a_stop_signal_cuts_the_wait_short() -> None:
    breaker, _, stop = make()
    feed(breaker, 429, 5)
    stop.set()
    with pytest.raises(AgentStoppingError):
        await breaker.before_request()


async def test_a_stop_signal_releases_a_request_waiting_for_the_probe() -> None:
    breaker, _, stop = make()
    feed(breaker, 429, 5)
    await breaker.before_request()
    waiting = asyncio.create_task(breaker.before_request())
    await asyncio.sleep(0.01)
    stop.set()
    with pytest.raises(AgentStoppingError):
        await asyncio.wait_for(waiting, 1)


# --- в клиенте цели -------------------------------------------------------------------------


async def test_the_target_client_stops_sending_during_the_pause_and_resumes_after_a_probe() -> None:
    clock = Clock()
    breaker, _, _ = make(clock, base_pause_s=60.0)
    seen: list[int] = []
    answers = iter([429] * 5 + [200] * 3)

    def handler(request: httpx.Request) -> httpx.Response:
        status = next(answers)
        seen.append(status)
        return httpx.Response(status)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = TargetClient(http, breaker=breaker)
    for _ in range(5):
        assert (await client.get("http://mock:8001/x")).status == 429
    assert breaker.state is BreakerState.OPEN
    assert (await client.get("http://mock:8001/x")).status == 200  # проба после паузы
    assert clock.pauses == [60.0]
    assert breaker.state is BreakerState.CLOSED
    assert (await client.get("http://mock:8001/x")).status == 200
    assert len(seen) == 7


async def test_stopping_the_agent_ends_a_request_held_by_the_breaker() -> None:
    breaker, _, stop = make()
    feed(breaker, 429, 5)
    stop.set()
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(TargetUnavailableError):
        await TargetClient(http, breaker=breaker).get("http://mock:8001/x")
