"""Снимки ресурсов агентов в worker_metrics (6.17)."""

from datetime import UTC, datetime, timedelta

import pytest
from coordinator.background.metrics import prune, snapshot_metrics
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration

RESOURCES = {
    "cpu_percent": 12.5,
    "memory_used": 400,
    "memory_total": 1000,
    "disk_free": 10_000_000,
    "disk_total": 50_000_000,
}


async def register_and_beat(api: Api, name: str, resources: dict[str, object] | None) -> int:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": fresh_key(), "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    body: dict[str, object] = {"idempotency_key": fresh_key()}
    if resources is not None:
        body["resources"] = resources
    beat = await api.client.post(
        f"/api/workers/{data['worker_id']}/heartbeat",
        json=body,
        headers={"Authorization": f"Bearer {data['token']}"},
    )
    assert beat.status_code == 200, beat.text
    return int(data["worker_id"])


async def rows(api: Api, worker_id: int) -> list[tuple[object, ...]]:
    async with api.app.state.session_factory() as session:
        result = await session.execute(
            text("SELECT metrics FROM worker_metrics WHERE worker_id = :w ORDER BY ts"),
            {"w": worker_id},
        )
        return [tuple(r) for r in result]


async def test_a_snapshot_is_written_for_an_agent_with_fresh_resources(api: Api) -> None:
    alive = await register_and_beat(api, "met-a", RESOURCES)
    silent = await register_and_beat(api, "met-b", None)  # ресурсов не прислал
    async with api.app.state.session_factory() as session, session.begin():
        written = await snapshot_metrics(session, api.app.state.redis)
    assert written >= 1
    [(metrics,)] = await rows(api, alive)
    assert metrics["cpu_percent"] == 12.5  # type: ignore[index]
    assert metrics["downloads_active"] == 0  # type: ignore[index]
    assert await rows(api, silent) == []


async def test_an_agent_whose_snapshot_expired_is_skipped(api: Api) -> None:
    worker = await register_and_beat(api, "met-gone", RESOURCES)
    await api.app.state.redis.flushdb()  # снимок heartbeat пропал: агент молчит
    async with api.app.state.session_factory() as session, session.begin():
        await snapshot_metrics(session, api.app.state.redis)
    assert await rows(api, worker) == []


async def test_prune_removes_only_old_snapshots(api: Api) -> None:
    worker = await register_and_beat(api, "met-old", RESOURCES)
    now = datetime.now(UTC)
    async with api.app.state.session_factory() as session, session.begin():
        for age in (10, 1):
            await session.execute(
                text("INSERT INTO worker_metrics (worker_id, ts, metrics) VALUES (:w, :t, '{}')"),
                {"w": worker, "t": now - timedelta(days=age)},
            )
        removed = await prune(session, retention_days=7, now=now)
    assert removed == 1
    assert len(await rows(api, worker)) == 1
