import asyncio
import statistics
import time

import pytest
from agent.client import CoordinatorError, TransientError, UnauthorizedError
from agent.heartbeat import AgentState, heartbeat_loop
from agent.registration import RegistrationRefusedError
from shared.protocol import ActiveDownload, Command, HeartbeatResponse, ResourceSnapshot


def response(
    rps: float = 5.0, threads: int = 8, commands: tuple[Command, ...] = ()
) -> HeartbeatResponse:
    return HeartbeatResponse(rps_quota=rps, threads=threads, commands=list(commands))


class FakeClient:
    """Клиент-двойник: отвечает по списку (ответ или исключение) и пишет вызовы."""

    def __init__(self, *answers: HeartbeatResponse | Exception, interval: float = 0.02) -> None:
        self.answers = list(answers)
        self.heartbeat_interval_s = interval
        self.calls: list[tuple[ResourceSnapshot | None, list[ActiveDownload]]] = []
        self.times: list[float] = []

    async def heartbeat(
        self,
        resources: ResourceSnapshot | None = None,
        downloads: list[ActiveDownload] | None = None,
    ) -> HeartbeatResponse:
        self.calls.append((resources, downloads or []))
        self.times.append(time.monotonic())
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def run_for(seconds: float, **kwargs: object) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(heartbeat_loop(stop=stop, **kwargs))  # type: ignore[arg-type]
    await asyncio.sleep(seconds)
    stop.set()
    await asyncio.wait_for(task, timeout=2)


def fresh_state() -> AgentState:
    return AgentState(threads=16)


# --- ритм -----------------------------------------------------------------------------------


async def test_the_first_heartbeat_is_sent_at_once_and_then_regularly() -> None:
    client = FakeClient(response())
    await run_for(0.25, client=client, state=fresh_state())
    assert len(client.calls) >= 5
    gaps = [b - a for a, b in zip(client.times, client.times[1:], strict=False)]
    # по медиане: отдельный промежуток на Windows и под нагрузкой скачет (таймер ~15 мс)
    assert 0.015 <= statistics.median(gaps) <= 0.2


async def test_the_interval_comes_from_the_client() -> None:
    slow = FakeClient(response(), interval=10.0)
    await run_for(0.15, client=slow, state=fresh_state())
    assert len(slow.calls) == 1  # потом ждёт 10 секунд, а остановка не ждёт


async def test_stop_interrupts_a_long_wait_quickly() -> None:
    client = FakeClient(response(), interval=60.0)
    stop = asyncio.Event()
    task = asyncio.create_task(heartbeat_loop(client, fresh_state(), stop))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    started = time.monotonic()
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert time.monotonic() - started < 1


async def test_an_already_set_stop_sends_nothing() -> None:
    client = FakeClient(response())
    stop = asyncio.Event()
    stop.set()
    await heartbeat_loop(client, fresh_state(), stop)  # type: ignore[arg-type]
    assert client.calls == []


# --- состояние по ответам -------------------------------------------------------------------


async def test_the_state_follows_the_last_answer() -> None:
    state = fresh_state()
    client = FakeClient(response(rps=12.5, threads=32))
    await run_for(0.1, client=client, state=state)
    assert (state.rps_quota, state.threads) == (12.5, 32)
    assert state.heartbeats_ok >= 2
    assert not state.paused and not state.cancel_requested


async def test_the_commands_set_flags_and_vanish_with_the_command() -> None:
    state = fresh_state()
    seen: list[tuple[bool, bool]] = []

    class Spy(FakeClient):
        async def heartbeat(self, resources=None, downloads=None):  # type: ignore[no-untyped-def]
            seen.append((state.paused, state.cancel_requested))
            return await super().heartbeat(resources, downloads)

    client = Spy(
        response(commands=(Command.PAUSE,)),
        response(commands=(Command.PAUSE, Command.CANCEL)),
        response(commands=(Command.CANCEL,)),
        response(),
    )
    await run_for(0.2, client=client, state=state)
    # состояние перед каждым следующим heartbeat: ничего, пауза, пауза и отмена, отмена, ничего
    assert seen[:5] == [
        (False, False),
        (True, False),
        (True, True),
        (False, True),
        (False, False),
    ]
    assert not state.paused and not state.cancel_requested


# --- что отправляется -----------------------------------------------------------------------


async def test_resources_and_downloads_are_sent_every_time() -> None:
    client = FakeClient(response())
    counter = {"n": 0}

    async def resources() -> ResourceSnapshot:
        counter["n"] += 1
        return ResourceSnapshot(open_files=counter["n"])

    def downloads() -> list[ActiveDownload]:
        return [ActiveDownload(item_id=9, bytes_done=counter["n"])]

    await run_for(
        0.12, client=client, state=fresh_state(), resources=resources, downloads=downloads
    )
    assert len(client.calls) >= 3
    for index, (snapshot, active) in enumerate(client.calls, start=1):
        assert snapshot is not None and snapshot.open_files == index
        assert active == [ActiveDownload(item_id=9, bytes_done=index)]


# --- сбои -----------------------------------------------------------------------------------


async def test_an_unavailable_coordinator_does_not_stop_the_loop() -> None:
    state = fresh_state()
    client = FakeClient(TransientError("down"), TransientError("down"), response(threads=24))
    await run_for(0.25, client=client, state=state)
    assert state.threads == 24  # дождался, пока координатор вернётся
    assert len(client.calls) >= 3


async def test_other_coordinator_errors_are_logged_and_the_loop_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = FakeClient(CoordinatorError(500, "boom", "internal"), response())
    with caplog.at_level("WARNING", logger="agent.heartbeat"):
        await run_for(0.12, client=client, state=fresh_state())
    assert "boom" in caplog.text
    assert len(client.calls) >= 2


async def test_a_rejected_token_triggers_one_re_registration_and_the_loop_continues() -> None:
    client = FakeClient(UnauthorizedError(401, "invalid_token", "invalid token"), response())
    registrations = {"n": 0}

    async def reregister() -> None:
        registrations["n"] += 1

    state = fresh_state()
    await run_for(0.12, client=client, state=state, reregister=reregister)
    assert registrations["n"] == 1
    assert state.heartbeats_ok >= 1
    # новый heartbeat идёт сразу после перерегистрации, не через интервал
    assert client.times[1] - client.times[0] < 0.015


async def test_without_a_re_registration_hook_a_rejected_token_is_fatal() -> None:
    client = FakeClient(UnauthorizedError(401, "invalid_token", "invalid token"))
    with pytest.raises(UnauthorizedError):
        await heartbeat_loop(client, fresh_state(), asyncio.Event())  # type: ignore[arg-type]


async def test_a_refusal_during_re_registration_stops_the_agent() -> None:
    client = FakeClient(UnauthorizedError(401, "invalid_token", "invalid token"))

    async def reregister() -> None:
        raise RegistrationRefusedError("registration refused: 401 bad_enrollment_key: no")

    with pytest.raises(RegistrationRefusedError):
        await heartbeat_loop(client, fresh_state(), asyncio.Event(), reregister=reregister)  # type: ignore[arg-type]


async def test_a_failing_resource_provider_is_not_swallowed_silently() -> None:
    client = FakeClient(response())

    async def resources() -> ResourceSnapshot:
        raise RuntimeError("psutil exploded")

    with pytest.raises(RuntimeError, match="psutil exploded"):
        await heartbeat_loop(client, fresh_state(), asyncio.Event(), resources=resources)  # type: ignore[arg-type]


def test_state_apply_counts_successes() -> None:
    state = fresh_state()
    state.apply(response(rps=3.0, threads=4))
    state.apply(response(commands=(Command.CANCEL,)))
    assert (state.heartbeats_ok, state.rps_quota, state.threads) == (2, 5.0, 8)
    assert state.cancel_requested and not state.paused
