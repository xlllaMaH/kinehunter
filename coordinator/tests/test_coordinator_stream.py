"""SSE живых цифр (6.16). Поток проверяется самим генератором: тестовый HTTP-клиент буферизует
ответ целиком и бесконечный поток не отдаёт."""

import asyncio
import json

import pytest
from coordinator.api import stream
from coordinator.services import aggregate
from coordinator_stack import Api

pytestmark = pytest.mark.integration


def parse(frame: str) -> tuple[str | None, object]:
    event = data = None
    for line in frame.strip().splitlines():
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            data = json.loads(line[6:])
    return event, data


class Disconnect:
    """Клиент отключается после заданного числа проверок."""

    def __init__(self, after: int) -> None:
        self.left = after

    async def __call__(self) -> bool:
        self.left -= 1
        return self.left < 0


async def test_a_new_subscriber_gets_the_last_snapshot_at_once(api: Api) -> None:
    redis = api.app.state.redis
    await aggregate.publish(redis, {"ts": 1.0, "jobs": [], "workers": [], "totals": {}})
    frames = [f async for f in stream.events(redis, Disconnect(0))]
    assert frames[0].startswith("retry: ")
    event, data = parse(frames[1])
    assert event == "snapshot"
    assert data["ts"] == 1.0  # type: ignore[index]


async def test_no_snapshot_means_no_snapshot_frame_just_retry(api: Api) -> None:
    redis = api.app.state.redis
    await redis.delete(aggregate.SNAPSHOT_KEY)
    frames = [f async for f in stream.events(redis, Disconnect(0))]
    assert len(frames) == 1


async def test_new_snapshots_are_forwarded_while_connected(api: Api) -> None:
    redis = api.app.state.redis
    received: list[object] = []

    async def reader() -> None:
        async for frame in stream.events(redis, Disconnect(30), poll_s=0.1):
            event, data = parse(frame)
            if event == "snapshot":
                received.append(data)
                if len(received) == 2:
                    return

    task = asyncio.create_task(reader())
    await asyncio.sleep(0.5)  # подписка оформлена
    await aggregate.publish(redis, {"ts": 10.0, "jobs": [], "workers": [], "totals": {}})
    await aggregate.publish(redis, {"ts": 11.0, "jobs": [], "workers": [], "totals": {}})
    await asyncio.wait_for(task, timeout=10)
    assert [d["ts"] for d in received] == [10.0, 11.0]  # type: ignore[index]


async def test_silence_is_filled_with_pings(api: Api) -> None:
    redis = api.app.state.redis
    await redis.delete(aggregate.SNAPSHOT_KEY)
    frames = [f async for f in stream.events(redis, Disconnect(6), keepalive_s=0.2, poll_s=0.1)]
    assert ": ping\n\n" in frames


async def test_the_subscription_is_closed_when_the_client_leaves(api: Api) -> None:
    redis = api.app.state.redis

    async def channels() -> int:
        return int((await redis.pubsub_numsub(aggregate.CHANNEL))[0][1])

    before = await channels()
    _ = [f async for f in stream.events(redis, Disconnect(2), poll_s=0.05)]
    await asyncio.sleep(0.2)
    assert await channels() == before


async def test_the_route_is_event_stream_and_limits_open_streams(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stream, "MAX_STREAMS", 0)
    refused = await api.client.get("/api/stream")
    assert refused.status_code == 503
    assert refused.json()["code"] == "too_many_streams"
