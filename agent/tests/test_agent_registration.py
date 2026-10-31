import asyncio
from pathlib import Path

import httpx
import pytest
from agent.client import CoordinatorClient
from agent.config import AgentSettings
from agent.main import serve
from agent.registration import (
    MAX_PAUSE_S,
    RegistrationRefusedError,
    agent_version,
    register,
    wait_or_stop,
)
from shared.protocol import ResourceSnapshot

KEY = "enroll-secret"
OK = {"worker_id": 7, "token": "7.tok", "heartbeat_interval_s": 5.0}


def settings_for(tmp_path: Path) -> AgentSettings:
    return AgentSettings(
        worker_name="worker-01",
        coordinator_url="http://coordinator:8000",
        threads=16,
        storage_path=tmp_path,
        AGENT_ENROLLMENT_KEY=KEY,  # type: ignore[call-arg]
    )


class Scripted:
    """Ответы по очереди: Response или исключение; запоминает запросы."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def client_for(script: Scripted) -> CoordinatorClient:
    async def no_sleep(seconds: float) -> None:
        return None

    http = httpx.AsyncClient(transport=httpx.MockTransport(script), base_url="http://coordinator")
    return CoordinatorClient(http, enrollment_key=KEY, attempts=1, sleep=no_sleep)


def ok() -> httpx.Response:
    return httpx.Response(200, json=OK)


def down() -> httpx.Response:
    return httpx.Response(503, json={"code": "x", "detail": "down"})


class Pauses:
    """Подмена ожидания: пишет паузы и не ждёт, может «остановить» агента на n-й паузе."""

    def __init__(self, stop_at: int | None = None) -> None:
        self.delays: list[float] = []
        self.stop_at = stop_at

    async def __call__(self, stop: asyncio.Event, seconds: float) -> bool:
        self.delays.append(seconds)
        if self.stop_at is not None and len(self.delays) >= self.stop_at:
            stop.set()
        return stop.is_set()


async def test_registration_succeeds_on_the_first_try(tmp_path: Path) -> None:
    script = Scripted(ok())
    response = await register(client_for(script), settings_for(tmp_path), asyncio.Event())
    assert response is not None and response.worker_id == 7
    assert len(script.requests) == 1


async def test_the_request_carries_name_threads_and_version(tmp_path: Path) -> None:
    import json

    script = Scripted(ok())
    await register(client_for(script), settings_for(tmp_path), asyncio.Event())
    body = json.loads(script.requests[0].content)
    assert (body["name"], body["threads"], body["version"]) == (
        "worker-01",
        16,
        agent_version(),
    )
    assert script.requests[0].headers["x-enrollment-key"] == KEY


async def test_an_unavailable_coordinator_is_retried_with_growing_pauses(tmp_path: Path) -> None:
    script = Scripted(down(), httpx.ConnectError("refused"), down(), ok())
    pauses = Pauses()
    response = await register(
        client_for(script), settings_for(tmp_path), asyncio.Event(), pause=pauses
    )
    assert response is not None
    assert pauses.delays == [1.0, 2.0, 4.0]
    assert len(script.requests) == 4


async def test_the_pause_is_capped(tmp_path: Path) -> None:
    script = Scripted(*[down() for _ in range(9)], ok())
    pauses = Pauses()
    await register(client_for(script), settings_for(tmp_path), asyncio.Event(), pause=pauses)
    assert max(pauses.delays) == MAX_PAUSE_S
    assert pauses.delays[:5] == [1.0, 2.0, 4.0, 8.0, 16.0]


async def test_a_stop_while_waiting_ends_registration_without_a_result(tmp_path: Path) -> None:
    script = Scripted(down())
    result = await register(
        client_for(script), settings_for(tmp_path), asyncio.Event(), pause=Pauses(stop_at=2)
    )
    assert result is None
    assert len(script.requests) == 2


async def test_a_stop_before_the_start_does_not_call_the_coordinator(tmp_path: Path) -> None:
    script = Scripted(ok())
    stop = asyncio.Event()
    stop.set()
    assert await register(client_for(script), settings_for(tmp_path), stop) is None
    assert script.requests == []


@pytest.mark.parametrize("status", [401, 403, 422, 404])
async def test_a_refusal_is_final_and_does_not_leak_the_key(tmp_path: Path, status: int) -> None:
    script = Scripted(httpx.Response(status, json={"code": "bad_enrollment_key", "detail": "no"}))
    with pytest.raises(RegistrationRefusedError) as info:
        await register(client_for(script), settings_for(tmp_path), asyncio.Event())
    assert "bad_enrollment_key" in str(info.value)
    assert KEY not in str(info.value)
    assert len(script.requests) == 1  # без повторов


async def test_resources_are_sent_when_a_provider_is_given(tmp_path: Path) -> None:
    import json

    async def snapshot() -> ResourceSnapshot:
        return ResourceSnapshot(cpu_percent=12.5, open_files=4)

    script = Scripted(ok())
    await register(client_for(script), settings_for(tmp_path), asyncio.Event(), resources=snapshot)
    assert json.loads(script.requests[0].content)["resources"] == {
        "cpu_percent": 12.5,
        "open_files": 4,
    }


async def test_wait_or_stop_returns_early_on_the_event() -> None:
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.01, stop.set)
    assert await wait_or_stop(stop, 5.0) is True


async def test_wait_or_stop_returns_false_after_a_normal_pause() -> None:
    assert await wait_or_stop(asyncio.Event(), 0.01) is False


def test_the_version_is_a_non_empty_string() -> None:
    assert agent_version().count(".") >= 1


async def test_serve_registers_then_sends_heartbeats_until_the_stop(tmp_path: Path) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/workers/register":
            return httpx.Response(200, json=OK | {"heartbeat_interval_s": 0.05})
        return httpx.Response(200, json={"rps_quota": 5, "threads": 8, "commands": []})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://coordinator")
    stop = asyncio.Event()
    task = asyncio.create_task(serve(settings_for(tmp_path), stop, http=http))
    await asyncio.sleep(0.3)
    assert not task.done()
    assert seen[0] == "/api/workers/register"
    assert seen.count("/api/workers/7/heartbeat") >= 3  # регистрация и затем регулярные heartbeat
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert not http.is_closed  # чужой клиент serve не закрывает


async def test_serve_returns_when_stopped_before_the_coordinator_answers(tmp_path: Path) -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(Scripted(httpx.ConnectError("refused"))),
        base_url="http://coordinator",
    )
    stop = asyncio.Event()
    task = asyncio.create_task(serve(settings_for(tmp_path), stop, http=http))
    await asyncio.sleep(0.1)
    stop.set()
    await asyncio.wait_for(task, timeout=3)


async def test_serve_propagates_a_refusal(tmp_path: Path) -> None:
    script = Scripted(httpx.Response(401, json={"code": "bad_enrollment_key", "detail": "no"}))
    http = httpx.AsyncClient(transport=httpx.MockTransport(script), base_url="http://coordinator")
    with pytest.raises(RegistrationRefusedError):
        await serve(settings_for(tmp_path), asyncio.Event(), http=http)
