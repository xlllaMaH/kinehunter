"""Агрегатор живых цифр (6.15): скорость, ETA и счётчики в Redis."""

import json

import pytest
from coordinator.background.aggregator import aggregate_once
from coordinator.services import aggregate
from coordinator_stack import Api
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "ag", "range_end": 999, "chunk_size": 100, "autostart": True} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def collect(api: Api, now: float) -> dict[str, object]:
    async with api.app.state.session_factory() as session:
        return await aggregate.collect(session, api.app.state.redis, now=now)


def entry(snapshot: dict[str, object], job_id: int) -> dict[str, object]:
    return next(j for j in snapshot["jobs"] if j["id"] == job_id)  # type: ignore[attr-defined]


async def test_speed_and_eta_come_from_the_difference_between_passes(api: Api) -> None:
    job_id = await create(api)
    first = entry(await collect(api, 1000.0), job_id)
    assert first["ids_per_s"] == 0  # первый проход: сравнивать не с чем
    assert first["eta_s"] is None
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE range_chunks SET next_id = 150 WHERE job_id = :j AND start = 100"),
            {"j": job_id},
        )
    second = entry(await collect(api, 1002.0), job_id)
    # +50 id за 2 с = 25 id/с, но прежняя скорость 0 сглаживает: 0.4 * 25
    assert second["ids_per_s"] == pytest.approx(10.0)
    assert second["ids_processed"] == 50
    assert second["ids_total"] == 1000
    assert second["eta_s"] == int(950 / 10.0)


async def test_counters_files_and_bytes(api: Api) -> None:
    job_id = await create(api, name="ag-c")
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO items (job_id, external_id, status) VALUES "
                "(:j, 1, 'completed'), (:j, 2, 'not_found'), (:j, 3, 'downloading')"
            ),
            {"j": job_id},
        )
        await session.execute(
            text(
                "INSERT INTO downloads (item_id, status, bytes_done) "
                "SELECT id, 'completed', 500 FROM items WHERE job_id = :j AND external_id = 1"
            ),
            {"j": job_id},
        )
        await session.execute(
            text(
                "INSERT INTO files (download_id, path, size, sha256) "
                "SELECT d.id, '/x', 500, repeat('b', 64) FROM downloads d "
                "JOIN items i ON i.id = d.item_id WHERE i.job_id = :j"
            ),
            {"j": job_id},
        )
    job = entry(await collect(api, 2000.0), job_id)
    assert job["files"] == 1
    assert job["bytes"] == 500
    assert job["found"] == 2  # completed и downloading: найденные, not_found не считается
    assert job["items"] == {"completed": 1, "not_found": 1, "downloading": 1}
    assert job["chunks"] == {"pending": 10}


async def test_only_active_jobs_are_listed_and_workers_are_included(api: Api) -> None:
    active = await create(api, name="ag-a")
    stopped = await create(api, name="ag-s")
    await api.client.post(f"/api/jobs/{stopped}/stop")
    snapshot = await collect(api, 3000.0)
    ids = [j["id"] for j in snapshot["jobs"]]  # type: ignore[attr-defined]
    assert active in ids
    assert stopped not in ids
    assert "workers" in snapshot
    assert snapshot["totals"]["jobs_running"] >= 1  # type: ignore[index]


async def test_aggregate_once_publishes_to_redis_and_the_channel(api: Api) -> None:
    await create(api, name="ag-p")
    redis = api.app.state.redis
    pubsub = redis.pubsub()
    await pubsub.subscribe(aggregate.CHANNEL)
    await pubsub.get_message(timeout=1)  # подтверждение подписки
    assert await aggregate_once(api.app.state.session_factory, redis) is True
    stored = await aggregate.load_snapshot(redis)
    assert stored is not None and stored["jobs"]
    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=2)
    assert message is not None
    assert json.loads(message["data"])["ts"] == stored["ts"]
    assert 0 < await redis.ttl(aggregate.SNAPSHOT_KEY) <= aggregate.SNAPSHOT_TTL_S
    await pubsub.aclose()
