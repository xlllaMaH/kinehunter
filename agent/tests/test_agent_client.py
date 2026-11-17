import json
import random
from collections.abc import Callable

import httpx
import pytest
from agent.client import (
    ConflictError,
    CoordinatorClient,
    CoordinatorError,
    TransientError,
    UnauthorizedError,
)
from shared.protocol import ActiveDownload, ItemResult, ResourceSnapshot
from shared.statuses import ItemStatus

ENROLL = "enroll-secret"
TOKEN = "7.token-secret-part"
Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []

    def transport(self) -> httpx.MockTransport:
        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.handler(request)

        return httpx.MockTransport(respond)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def bodies(self) -> list[dict[str, object]]:
        return [json.loads(r.content) for r in self.requests]


def make(handler: Handler, **kwargs: object) -> tuple[CoordinatorClient, Recorder]:
    recorder = Recorder(handler)
    http = httpx.AsyncClient(transport=recorder.transport(), base_url="http://coordinator")
    client = CoordinatorClient(
        http,
        enrollment_key=ENROLL,
        sleep=recorder.sleep,
        rng=random.Random(1),
        **kwargs,  # type: ignore[arg-type]
    )
    return client, recorder


def registered(handler: Handler, **kwargs: object) -> tuple[CoordinatorClient, Recorder]:
    client, recorder = make(handler, **kwargs)
    client.worker_id, client._token = 7, TOKEN
    return client, recorder


def json_response(body: object, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


def error(status: int, code: str = "boom", detail: str = "no way") -> httpx.Response:
    return json_response({"code": code, "detail": detail}, status)


# --- регистрация ----------------------------------------------------------------------------


async def test_register_sends_the_key_and_keeps_the_credentials() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return json_response({"worker_id": 7, "token": TOKEN, "heartbeat_interval_s": 3.0})

    client, rec = make(handler)
    response = await client.register("worker-01", 16, version="0.1")
    assert (response.worker_id, client.worker_id, client.heartbeat_interval_s) == (7, 7, 3.0)
    request = rec.requests[0]
    assert request.url.path == "/api/workers/register"
    assert request.headers["x-enrollment-key"] == ENROLL
    assert "authorization" not in request.headers
    body = rec.bodies()[0]
    assert (body["name"], body["threads"], body["version"]) == ("worker-01", 16, "0.1")
    assert body["idempotency_key"]


async def test_calls_before_registration_are_refused() -> None:
    client, rec = make(lambda r: json_response({}))
    with pytest.raises(RuntimeError, match="not registered"):
        await client.lease()
    assert rec.requests == []


async def test_the_secrets_are_not_in_repr() -> None:
    client, _ = registered(lambda r: json_response({}))
    assert TOKEN not in repr(client) and ENROLL not in repr(client)
    assert "worker_id=7" in repr(client)


# --- вызовы ---------------------------------------------------------------------------------


async def test_every_call_uses_the_bearer_token_and_the_agent_path() -> None:
    answers = {
        "heartbeat": {"rps_quota": 5, "threads": 8, "commands": ["pause"]},
        "lease": {"chunk": None, "wait_s": 5},
        "progress": {"ok": True},
        "complete": {"ok": True},
        "fail": {"ok": True},
        "downloads/claim": {"granted": True, "download_id": 3},
        "downloads/queued": {
            "items": [
                {
                    "item_id": 4,
                    "external_id": 77,
                    "manifest_url": "http://mock:8001/77/master.m3u8",
                    "title": "T",
                }
            ]
        },
        "downloads/done": {"ok": True},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        action = request.url.path.removeprefix("/api/workers/7/")
        return json_response(answers[action])

    client, rec = registered(handler)
    result = ItemResult(external_id=1, status=ItemStatus.NOT_FOUND, http_status=404)
    heartbeat = await client.heartbeat(
        ResourceSnapshot(cpu_percent=1.5), [ActiveDownload(item_id=2)]
    )
    assert [c.value for c in heartbeat.commands] == ["pause"]
    assert (await client.lease()).wait_s == 5
    assert (await client.progress(9, [result], 10)).ok
    assert (await client.complete(9)).ok
    assert (await client.fail(9, "disk full")).ok
    claim = await client.claim_download(2)
    assert claim.granted and claim.download_id == 3
    queued = await client.queued_downloads(5)
    assert [(i.item_id, i.external_id, i.title) for i in queued.items] == [(4, 77, "T")]
    assert (await client.download_done(3, "a/b.mp4", 10, "a" * 64)).ok
    assert [r.url.path.removeprefix("/api/workers/7/") for r in rec.requests] == list(answers)
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in rec.requests)


async def test_request_bodies_follow_the_protocol() -> None:
    client, rec = registered(lambda r: json_response({"ok": True}))
    result = ItemResult(external_id=5, status=ItemStatus.FOUND, http_status=200, title="T")
    await client.progress(9, [result], 6)
    body = rec.bodies()[0]
    assert (body["chunk_id"], body["next_id"]) == (9, 6)
    assert body["results"] == [
        {"external_id": 5, "status": "found", "http_status": 200, "title": "T"}
    ]


# --- idempotency_key и повторы --------------------------------------------------------------


async def test_each_call_has_its_own_key() -> None:
    client, rec = registered(lambda r: json_response({"ok": True}))
    await client.complete(1)
    await client.complete(1)
    keys = [b["idempotency_key"] for b in rec.bodies()]
    assert len(set(keys)) == 2


async def test_a_retry_repeats_the_same_key() -> None:
    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        return error(503) if state["calls"] < 3 else json_response({"ok": True})

    client, rec = registered(handler)
    assert (await client.complete(4)).ok
    assert state["calls"] == 3
    keys = {b["idempotency_key"] for b in rec.bodies()}
    assert len(keys) == 1  # три запроса, один ключ: координатор не выполнит дважды
    assert len(rec.sleeps) == 2


async def test_transport_errors_are_retried() -> None:
    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["calls"] == 1:
            raise httpx.ConnectError("refused")
        return json_response({"ok": True})

    client, _ = registered(handler)
    assert (await client.complete(4)).ok
    assert state["calls"] == 2


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_temporary_statuses_are_retried(status: int) -> None:
    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        return error(status) if state["calls"] == 1 else json_response({"ok": True})

    client, _ = registered(handler)
    assert (await client.complete(4)).ok


async def test_when_retries_run_out_a_transient_error_is_raised() -> None:
    client, rec = registered(lambda r: error(503), attempts=3)
    with pytest.raises(TransientError):
        await client.complete(4)
    assert len(rec.requests) == 3
    assert len(rec.sleeps) == 2


async def test_the_pauses_grow_and_are_capped() -> None:
    client, rec = registered(lambda r: error(503), attempts=6, backoff_base=1.0, backoff_max=4.0)
    with pytest.raises(TransientError):
        await client.complete(4)
    bases = [1.0, 2.0, 4.0, 4.0, 4.0]
    assert len(rec.sleeps) == 5
    for pause, base in zip(rec.sleeps, bases, strict=True):
        assert base <= pause <= base * 1.25  # база плюс небольшой разброс


@pytest.mark.parametrize("status", [400, 404, 409, 422])
async def test_protocol_errors_are_not_retried(status: int) -> None:
    client, rec = registered(lambda r: error(status))
    with pytest.raises(CoordinatorError):
        await client.complete(4)
    assert len(rec.requests) == 1
    assert rec.sleeps == []


# --- ошибки ---------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_errors_become_unauthorized(status: int) -> None:
    client, _ = registered(lambda r: error(status, "invalid_token", "invalid token"))
    with pytest.raises(UnauthorizedError) as info:
        await client.lease()
    assert (info.value.status, info.value.code) == (status, "invalid_token")


async def test_a_conflict_carries_the_code_of_the_coordinator() -> None:
    client, _ = registered(lambda r: error(409, "chunk_not_owned", "the chunk is gone"))
    with pytest.raises(ConflictError) as info:
        await client.progress(1, [], 0)
    assert info.value.code == "chunk_not_owned"
    assert "the chunk is gone" in str(info.value)


async def test_an_error_without_a_proper_body_is_still_reported() -> None:
    client, _ = registered(lambda r: httpx.Response(404, text="<html>not found</html>"))
    with pytest.raises(CoordinatorError) as info:
        await client.complete(1)
    assert info.value.code == "unexpected_response"
    assert "<html>" not in str(info.value)


async def test_a_malformed_success_body_is_an_error() -> None:
    client, _ = registered(lambda r: json_response({"unexpected": True}))
    with pytest.raises(CoordinatorError, match="malformed"):
        await client.lease()


async def test_a_non_json_success_body_is_an_error() -> None:
    client, _ = registered(lambda r: httpx.Response(200, text="oops"))
    with pytest.raises(CoordinatorError, match="malformed"):
        await client.lease()


async def test_errors_and_logs_do_not_contain_secrets(caplog: pytest.LogCaptureFixture) -> None:
    client, _ = registered(lambda r: error(503), attempts=2)
    with caplog.at_level("DEBUG"), pytest.raises(TransientError) as info:
        await client.complete(1)
    assert TOKEN not in caplog.text and ENROLL not in caplog.text
    assert TOKEN not in str(info.value) and ENROLL not in str(info.value)


async def test_fail_carries_the_cancelled_flag_only_when_asked() -> None:
    client, rec = registered(lambda r: json_response({"ok": True}))
    await client.fail(9, "boom")
    await client.fail(9, "stop", cancelled=True)
    first, second = rec.bodies()
    assert first["cancelled"] is False
    assert second["cancelled"] is True


async def test_heartbeat_switches_to_the_new_token_after_a_rotation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body: dict[str, object] = {"rps_quota": 5, "threads": 4, "commands": []}
        if request.headers["authorization"] == f"Bearer {TOKEN}":
            body["new_token"] = "7.the-new-secret"
        return httpx.Response(200, json=body)

    client, recorder = registered(handler)
    first = await client.heartbeat()
    assert first.new_token == "7.the-new-secret"
    assert "the-new-secret" not in repr(first)  # токен не попадает в repr и логи
    await client.heartbeat()
    assert [r.headers["authorization"] for r in recorder.requests] == [
        f"Bearer {TOKEN}",
        "Bearer 7.the-new-secret",
    ]
