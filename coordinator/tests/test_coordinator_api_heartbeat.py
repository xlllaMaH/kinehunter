import json
from datetime import UTC, datetime

import pytest
from coordinator.db.session import create_engine
from coordinator.services.live import load_worker_snapshot, worker_key
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration

REGISTER = "/api/workers/register"


async def sql(api: Api, query: str, **params: object) -> list[tuple[object, ...]]:
    engine = create_engine(api.stack.database_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(query), params)
            return [tuple(r) for r in result.all()] if result.returns_rows else []
    finally:
        await engine.dispose()


async def register(api: Api, name: str) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        REGISTER,
        json={"idempotency_key": "r", "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def beat(api: Api, worker_id: int, headers: dict[str, str], **body: object):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{worker_id}/heartbeat",
        json={"idempotency_key": fresh_key()} | body,
        headers=headers,
    )


async def leased_chunk(api: Api, worker_id: int, job_status: str = "running") -> int:
    rows = await sql(
        api,
        "INSERT INTO jobs (name, range_start, status) VALUES ('hb-job', 0, :s) RETURNING id",
        s=job_status,
    )
    job_id = rows[0][0]
    rows = await sql(
        api,
        'INSERT INTO range_chunks (job_id, start, "end", next_id, status, leased_by, '
        "lease_expires_at) "
        "VALUES (:j, 0, 999, 0, 'leased', :w, clock_timestamp() + interval '3 seconds') "
        "RETURNING id",
        j=job_id,
        w=worker_id,
    )
    return int(rows[0][0])  # type: ignore[arg-type]


async def test_heartbeat_marks_the_worker_alive_and_answers_with_its_settings(api: Api) -> None:
    worker_id, headers = await register(api, "hb-basic")
    await sql(api, "UPDATE workers SET status = 'offline', threads = 32 WHERE id = :i", i=worker_id)
    before = datetime.now(UTC)
    response = await beat(api, worker_id, headers)
    assert response.status_code == 200
    data = response.json()
    assert data["threads"] == 32  # число потоков задаёт координатор
    assert data["commands"] == []
    assert 0 < data["rps_quota"] <= 100
    status, seen = (
        await sql(api, "SELECT status, last_heartbeat FROM workers WHERE id = :i", i=worker_id)
    )[0]
    assert status == "online"
    assert isinstance(seen, datetime) and seen >= before


async def test_the_request_needs_a_token_of_the_same_worker(api: Api) -> None:
    worker_id, headers = await register(api, "hb-auth")
    other_id, other_headers = await register(api, "hb-auth-other")
    assert (await beat(api, worker_id, {})).status_code == 401
    assert (await beat(api, worker_id, other_headers)).status_code == 403
    assert (await beat(api, other_id, other_headers)).status_code == 200
    assert headers != other_headers


async def test_heartbeat_extends_the_leases_of_the_worker(api: Api) -> None:
    worker_id, headers = await register(api, "hb-lease")
    chunk_id = await leased_chunk(api, worker_id)
    await beat(api, worker_id, headers)
    (expires,) = (
        await sql(api, "SELECT lease_expires_at FROM range_chunks WHERE id = :i", i=chunk_id)
    )[0]
    assert isinstance(expires, datetime)
    assert (expires - datetime.now(UTC)).total_seconds() > 20  # было 3 секунды, стало около 30


async def test_heartbeat_does_not_touch_the_leases_of_other_workers(api: Api) -> None:
    mine, headers = await register(api, "hb-mine")
    other, _ = await register(api, "hb-other")
    foreign = await leased_chunk(api, other)
    await beat(api, mine, headers)
    (expires,) = (
        await sql(api, "SELECT lease_expires_at FROM range_chunks WHERE id = :i", i=foreign)
    )[0]
    assert isinstance(expires, datetime)
    assert (expires - datetime.now(UTC)).total_seconds() < 10


async def test_the_snapshot_goes_to_redis_with_a_ttl(api: Api) -> None:
    worker_id, headers = await register(api, "hb-redis")
    await beat(
        api,
        worker_id,
        headers,
        resources={"cpu_percent": 12.5, "open_files": 3},
        downloads=[{"item_id": 7, "bytes_done": 100}],
    )
    snapshot = await load_worker_snapshot(api.app.state.redis, worker_id)
    assert snapshot is not None
    assert snapshot["name"] == "hb-redis" and snapshot["status"] == "online"
    assert snapshot["resources"]["cpu_percent"] == 12.5
    assert snapshot["downloads"] == [{"item_id": 7, "bytes_done": 100}]
    assert "ts" in snapshot
    ttl = await api.app.state.redis.ttl(worker_key(worker_id))
    assert 0 < ttl <= 15


async def test_a_snapshot_vanishes_when_the_agent_goes_silent(api: Api) -> None:
    worker_id, headers = await register(api, "hb-gone")
    await beat(api, worker_id, headers)
    await api.app.state.redis.expire(worker_key(worker_id), 1)
    import asyncio

    await asyncio.sleep(1.2)
    assert await load_worker_snapshot(api.app.state.redis, worker_id) is None


async def test_heartbeat_survives_a_dead_redis(api: Api) -> None:
    class DeadRedis:
        async def set(self, *args: object, **kwargs: object) -> None:
            raise ConnectionError("redis://user:s3cret@host is down")

    worker_id, headers = await register(api, "hb-noredis")
    api.app.state.redis = DeadRedis()
    response = await beat(api, worker_id, headers)
    assert response.status_code == 200
    assert "s3cret" not in response.text
    (status,) = (await sql(api, "SELECT status FROM workers WHERE id = :i", i=worker_id))[0]
    assert status == "online"  # источник истины остался в Postgres


async def test_a_disabled_worker_is_told_to_pause(api: Api) -> None:
    worker_id, headers = await register(api, "hb-disabled")
    await sql(api, "UPDATE workers SET status = 'disabled' WHERE id = :i", i=worker_id)
    data = (await beat(api, worker_id, headers)).json()
    assert data["commands"] == ["pause"]
    (status,) = (await sql(api, "SELECT status FROM workers WHERE id = :i", i=worker_id))[0]
    assert status == "disabled"  # heartbeat не включает отключённого агента


@pytest.mark.parametrize("job_status", ["stopping", "stopped", "failed"])
async def test_an_agent_holding_a_block_of_a_stopped_job_is_told_to_cancel(
    api: Api, job_status: str
) -> None:
    worker_id, headers = await register(api, f"hb-cancel-{job_status}")
    await leased_chunk(api, worker_id, job_status=job_status)
    assert (await beat(api, worker_id, headers)).json()["commands"] == ["cancel"]


@pytest.mark.parametrize("job_status", ["running", "pausing", "paused", "completed"])
async def test_other_job_states_do_not_cancel_the_agent(api: Api, job_status: str) -> None:
    worker_id, headers = await register(api, f"hb-keep-{job_status}")
    await leased_chunk(api, worker_id, job_status=job_status)
    assert (await beat(api, worker_id, headers)).json()["commands"] == []


async def test_the_rps_quota_is_shared_between_online_workers(api: Api) -> None:
    await sql(api, "UPDATE workers SET status = 'offline'")
    first, headers = await register(api, "hb-q1")
    alone = (await beat(api, first, headers)).json()["rps_quota"]
    assert alone == 30.0  # весь общий лимит одному агенту
    for name in ("hb-q2", "hb-q3"):
        await register(api, name)
    shared = (await beat(api, first, headers)).json()["rps_quota"]
    assert shared == pytest.approx(10.0)  # поровну на троих


async def test_the_rps_quota_never_exceeds_the_hard_ceiling(api: Api) -> None:
    from shared.config import HARD_MAX_RPS

    worker_id, headers = await register(api, "hb-ceiling")
    assert (await beat(api, worker_id, headers)).json()["rps_quota"] <= HARD_MAX_RPS


@pytest.mark.parametrize(
    "body",
    [
        {"idempotency_key": ""},
        {"downloads": [{"item_id": -1}]},
        {"resources": {"cpu_percent": -1}},
        {"x": 1},
    ],
)
async def test_an_invalid_heartbeat_is_rejected(api: Api, body: dict[str, object]) -> None:
    worker_id, headers = await register(api, "hb-invalid")
    payload = {"idempotency_key": "k"} | body
    response = await api.client.post(
        f"/api/workers/{worker_id}/heartbeat", json=payload, headers=headers
    )
    assert response.status_code == 422


async def test_no_secret_is_stored_in_the_snapshot(api: Api) -> None:
    worker_id, headers = await register(api, "hb-secret")
    await beat(api, worker_id, headers)
    raw = await api.app.state.redis.get(worker_key(worker_id))
    token = headers["Authorization"].split(" ")[1]
    assert token not in raw
    assert json.loads(raw)["name"] == "hb-secret"


# --- отчёт о загрузках оживляет их (5.12) ---------------------------------------------------


async def claimed_download(api: Api, worker_id: int, headers: dict[str, str]) -> tuple[int, int]:
    """Элемент и активная загрузка агента: (item_id, download_id)."""
    job_id = (
        await sql(
            api,
            "INSERT INTO jobs (name, range_start, status) VALUES ('hb-dl', 0, 'running') "
            "RETURNING id",
        )
    )[0][0]
    item_id = int(
        (
            await sql(
                api,
                "INSERT INTO items (job_id, external_id, status) VALUES (:j, 5, 'found') "
                "RETURNING id",
                j=job_id,
            )
        )[0][0]  # type: ignore[arg-type]
    )
    response = await api.client.post(
        f"/api/workers/{worker_id}/downloads/claim",
        json={"idempotency_key": fresh_key(), "item_id": item_id},
        headers=headers,
    )
    return item_id, response.json()["download_id"]


async def test_a_heartbeat_with_the_download_refreshes_it_and_records_the_progress(
    api: Api,
) -> None:
    worker_id, headers = await register(api, "hb-dl-w")
    item_id, download_id = await claimed_download(api, worker_id, headers)
    await sql(
        api,
        "UPDATE downloads SET updated_at = clock_timestamp() - interval '5 minutes' WHERE id = :i",
        i=download_id,
    )

    response = await beat(
        api, worker_id, headers, downloads=[{"item_id": item_id, "bytes_done": 4096}]
    )
    assert response.status_code == 200
    rows = await sql(
        api,
        "SELECT bytes_done, updated_at > clock_timestamp() - interval '1 minute' "
        "FROM downloads WHERE id = :i",
        i=download_id,
    )
    assert rows == [(4096, True)]


async def test_a_heartbeat_without_the_download_leaves_it_to_go_stale(api: Api) -> None:
    worker_id, headers = await register(api, "hb-dl-silent")
    _, download_id = await claimed_download(api, worker_id, headers)
    await sql(
        api,
        "UPDATE downloads SET updated_at = clock_timestamp() - interval '5 minutes' WHERE id = :i",
        i=download_id,
    )
    await beat(api, worker_id, headers)  # агент жив, но эту загрузку не показывает
    rows = await sql(
        api,
        "SELECT updated_at < clock_timestamp() - interval '4 minutes' FROM downloads WHERE id = :i",
        i=download_id,
    )
    assert rows == [(True,)]


# --- деление RPS по потокам (5.13) ----------------------------------------------------------


async def rps_of(api: Api, worker_id: int, headers: dict[str, str]) -> float:
    return (await beat(api, worker_id, headers)).json()["rps_quota"]


async def test_the_rps_quota_follows_the_threads_of_online_workers(api: Api) -> None:
    await sql(api, "UPDATE workers SET status = 'offline'")
    small, small_h = await register(api, "hb-t16")
    medium, medium_h = await register(api, "hb-t32")
    large, large_h = await register(api, "hb-t64")
    for worker_id, threads in ((small, 16), (medium, 32), (large, 64)):
        await sql(api, "UPDATE workers SET threads = :t WHERE id = :i", t=threads, i=worker_id)

    quotas = [
        await rps_of(api, small, small_h),
        await rps_of(api, medium, medium_h),
        await rps_of(api, large, large_h),
    ]
    assert quotas == [pytest.approx(30 * 16 / 112), pytest.approx(30 * 32 / 112), 30 * 64 / 112]
    assert sum(quotas) == pytest.approx(30.0)


async def test_when_an_agent_goes_offline_the_others_get_more_at_their_next_heartbeat(
    api: Api,
) -> None:
    await sql(api, "UPDATE workers SET status = 'offline'")
    first, first_h = await register(api, "hb-leave1")
    second, _ = await register(api, "hb-leave2")
    for worker_id in (first, second):
        await sql(api, "UPDATE workers SET threads = 16 WHERE id = :i", i=worker_id)
    assert await rps_of(api, first, first_h) == pytest.approx(15.0)
    await sql(api, "UPDATE workers SET status = 'offline' WHERE id = :i", i=second)
    assert await rps_of(api, first, first_h) == pytest.approx(30.0)


async def test_a_new_agent_takes_its_share_from_the_others(api: Api) -> None:
    await sql(api, "UPDATE workers SET status = 'offline'")
    first, first_h = await register(api, "hb-join1")
    await sql(api, "UPDATE workers SET threads = 32 WHERE id = :i", i=first)
    assert await rps_of(api, first, first_h) == pytest.approx(30.0)
    joined, _ = await register(api, "hb-join2")
    await sql(api, "UPDATE workers SET threads = 32 WHERE id = :i", i=joined)
    assert await rps_of(api, first, first_h) == pytest.approx(15.0)


async def test_a_disabled_agent_still_gets_a_valid_quota(api: Api) -> None:
    await sql(api, "UPDATE workers SET status = 'offline'")
    worker_id, headers = await register(api, "hb-disabled")
    await sql(api, "UPDATE workers SET status = 'disabled' WHERE id = :i", i=worker_id)
    quota = await rps_of(api, worker_id, headers)
    assert 0 < quota <= 30.0


# --- свободное место агента (5.14) ----------------------------------------------------------


async def disk_free_of(api: Api, worker_id: int) -> object:
    return (await sql(api, "SELECT disk_free FROM workers WHERE id = :i", i=worker_id))[0][0]


async def test_a_heartbeat_stores_the_free_space_and_keeps_it_when_not_sent(api: Api) -> None:
    worker_id, headers = await register(api, "hb-disk")
    assert await disk_free_of(api, worker_id) is None
    await beat(api, worker_id, headers, resources={"disk_free": 7_000_000})
    assert await disk_free_of(api, worker_id) == 7_000_000
    await beat(api, worker_id, headers)  # без отчёта о ресурсах прежнее значение остаётся
    await beat(api, worker_id, headers, resources={"cpu_percent": 1.0})
    assert await disk_free_of(api, worker_id) == 7_000_000
    await beat(api, worker_id, headers, resources={"disk_free": 9_000_000})
    assert await disk_free_of(api, worker_id) == 9_000_000


async def test_the_lease_answer_is_wait_while_the_disk_is_nearly_full(api: Api) -> None:
    worker_id, headers = await register(api, "hb-lease-disk")
    await sql(api, "DELETE FROM jobs")
    await sql(
        api,
        "INSERT INTO jobs (name, range_start, range_end, status) VALUES ('j', 0, 999, 'running')",
    )
    await sql(
        api,
        'INSERT INTO range_chunks (job_id, start, "end", next_id, status) '
        "SELECT id, 0, 999, 0, 'pending' FROM jobs",
    )
    lease_url = f"/api/workers/{worker_id}/lease"

    async def ask() -> dict[str, object]:
        response = await api.client.post(
            lease_url, json={"idempotency_key": fresh_key()}, headers=headers
        )
        return response.json()

    await beat(api, worker_id, headers, resources={"disk_free": 5 * 1024 * 1024})  # 5 МБ
    assert (await ask()).get("chunk") is None
    await beat(api, worker_id, headers, resources={"disk_free": 5 * 1024**3})
    assert (await ask())["chunk"] is not None


# --- смена потоков доходит до агента (5.15) -------------------------------------------------


async def test_a_new_thread_count_reaches_the_agent_in_the_next_heartbeat(api: Api) -> None:
    await sql(api, "UPDATE workers SET status = 'offline'")
    worker_id, headers = await register(api, "hb-threads")
    before = (await beat(api, worker_id, headers)).json()
    await sql(api, "UPDATE workers SET threads = 9 WHERE id = :i", i=worker_id)
    after = (await beat(api, worker_id, headers)).json()
    assert before["threads"] == 4  # зарегистрирован с 4 потоками
    assert after["threads"] == 9


async def test_a_thread_change_also_moves_the_rps_shares_at_once(api: Api) -> None:
    await sql(api, "UPDATE workers SET status = 'offline'")
    first, first_h = await register(api, "hb-share-a")
    second, second_h = await register(api, "hb-share-b")
    for worker_id in (first, second):
        await sql(api, "UPDATE workers SET threads = 16 WHERE id = :i", i=worker_id)
    assert (await beat(api, first, first_h)).json()["rps_quota"] == pytest.approx(15.0)

    await sql(api, "UPDATE workers SET threads = 48 WHERE id = :i", i=second)
    quota_first = (await beat(api, first, first_h)).json()["rps_quota"]
    quota_second = (await beat(api, second, second_h)).json()["rps_quota"]
    assert quota_first == pytest.approx(7.5)  # 16 из 64 потоков
    assert quota_second == pytest.approx(22.5)  # 48 из 64
