import asyncio
from datetime import UTC, datetime

import pytest
from coordinator.db.session import create_engine
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from shared.protocol import LeaseResponse
from sqlalchemy import text

pytestmark = pytest.mark.integration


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
        "/api/workers/register",
        json={"idempotency_key": "r", "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def job_with_chunks(api: Api, *starts: int, status: str = "running") -> int:
    job_id = (
        await sql(
            api,
            "INSERT INTO jobs (name, range_start, status) VALUES ('lease-job', 0, :s) RETURNING id",
            s=status,
        )
    )[0][0]
    for start in starts:
        await sql(
            api,
            'INSERT INTO range_chunks (job_id, start, "end", next_id) VALUES (:j, :s, :e, :s)',
            j=job_id,
            s=start,
            e=start + 999,
        )
    return int(job_id)  # type: ignore[arg-type]


async def lease(api: Api, worker_id: int, headers: dict[str, str], key: str | None = None):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{worker_id}/lease",
        json={"idempotency_key": key or fresh_key()},
        headers=headers,
    )


@pytest.fixture(autouse=True)
async def quiet_queue(api: Api) -> None:
    """Блоки от других тестов этого файла не мешают: тест видит только свои."""
    await sql(
        api, "UPDATE range_chunks SET status = 'done', leased_by = NULL, lease_expires_at = NULL"
    )


async def test_a_block_is_leased_with_all_its_fields(api: Api) -> None:
    worker_id, headers = await register(api, "ls-basic")
    await job_with_chunks(api, 5000, 6000)
    response = await lease(api, worker_id, headers)
    assert response.status_code == 200
    parsed = LeaseResponse.model_validate(response.json())
    assert parsed.wait_s is None and parsed.chunk is not None
    chunk = parsed.chunk
    assert (chunk.start, chunk.end, chunk.next_id) == (5000, 5999, 5000)
    assert chunk.lease_until > datetime.now(UTC)
    (status, owner, attempt) = (
        await sql(
            api,
            "SELECT status, leased_by, attempt FROM range_chunks WHERE id = :i",
            i=chunk.chunk_id,
        )
    )[0]
    assert (status, owner, attempt) == ("leased", worker_id, 1)


async def test_with_nothing_to_give_the_agent_is_asked_to_wait(api: Api) -> None:
    worker_id, headers = await register(api, "ls-empty")
    data = (await lease(api, worker_id, headers)).json()
    assert data == {"chunk": None, "wait_s": 5.0}


@pytest.mark.parametrize("job_status", ["created", "paused", "pausing", "stopping", "stopped"])
async def test_a_job_that_is_not_running_gives_nothing(api: Api, job_status: str) -> None:
    worker_id, headers = await register(api, f"ls-{job_status}")
    await job_with_chunks(api, 0, status=job_status)
    data = (await lease(api, worker_id, headers)).json()
    assert data["chunk"] is None and data["wait_s"] == 5.0


async def test_a_disabled_agent_is_told_to_wait(api: Api) -> None:
    worker_id, headers = await register(api, "ls-disabled")
    await job_with_chunks(api, 0)
    await sql(api, "UPDATE workers SET status = 'disabled' WHERE id = :i", i=worker_id)
    assert (await lease(api, worker_id, headers)).json()["chunk"] is None


async def test_the_same_agent_asking_again_gets_the_same_block(api: Api) -> None:
    worker_id, headers = await register(api, "ls-again")
    await job_with_chunks(api, 0, 1000)
    first = (await lease(api, worker_id, headers, key="a")).json()["chunk"]
    again = (await lease(api, worker_id, headers, key="b")).json()["chunk"]
    assert again["chunk_id"] == first["chunk_id"]
    assert (await sql(api, "SELECT attempt FROM range_chunks WHERE id = :i", i=first["chunk_id"]))[
        0
    ][0] == 1


async def test_two_agents_get_two_different_blocks(api: Api) -> None:
    first_id, first_headers = await register(api, "ls-two-a")
    second_id, second_headers = await register(api, "ls-two-b")
    await job_with_chunks(api, 0, 1000)
    a = (await lease(api, first_id, first_headers)).json()["chunk"]
    b = (await lease(api, second_id, second_headers)).json()["chunk"]
    assert a is not None and b is not None and a["chunk_id"] != b["chunk_id"]
    assert (await lease(api, first_id, first_headers)).json()["chunk"]["chunk_id"] == a["chunk_id"]


async def test_a_block_of_a_lost_agent_is_taken_over_after_the_lease_expires(api: Api) -> None:
    lost_id, lost_headers = await register(api, "ls-lost")
    rescuer_id, rescuer_headers = await register(api, "ls-rescuer")
    await job_with_chunks(api, 0)
    taken = (await lease(api, lost_id, lost_headers)).json()["chunk"]
    assert (await lease(api, rescuer_id, rescuer_headers)).json()["chunk"] is None  # ещё держит
    await sql(
        api,
        "UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = :i",
        i=taken["chunk_id"],
    )
    rescued = (await lease(api, rescuer_id, rescuer_headers)).json()["chunk"]
    assert rescued["chunk_id"] == taken["chunk_id"]
    attempt = (
        await sql(api, "SELECT attempt FROM range_chunks WHERE id = :i", i=taken["chunk_id"])
    )[0][0]
    assert attempt == 2


async def test_the_lease_duration_comes_from_the_settings(api: Api) -> None:
    api.app.state.settings = api.app.state.settings.model_copy(update={"lease_seconds": 90})
    worker_id, headers = await register(api, "ls-90")
    await job_with_chunks(api, 0)
    until = datetime.fromisoformat(
        (await lease(api, worker_id, headers)).json()["chunk"]["lease_until"]
    )
    assert 60 < (until - datetime.now(UTC)).total_seconds() <= 91


async def test_the_wait_comes_from_the_settings(api: Api) -> None:
    api.app.state.settings = api.app.state.settings.model_copy(update={"lease_idle_wait_s": 12.5})
    worker_id, headers = await register(api, "ls-wait")
    assert (await lease(api, worker_id, headers)).json()["wait_s"] == 12.5


async def test_the_route_needs_the_token_of_the_same_agent(api: Api) -> None:
    worker_id, headers = await register(api, "ls-auth")
    other_id, other_headers = await register(api, "ls-auth-other")
    await job_with_chunks(api, 0)
    assert (await lease(api, worker_id, {})).status_code == 401
    assert (await lease(api, worker_id, other_headers)).status_code == 403
    assert (await sql(api, "SELECT count(*) FROM range_chunks WHERE leased_by IS NOT NULL"))[0][
        0
    ] == 0
    assert other_id != worker_id and headers != other_headers


async def test_the_key_is_required(api: Api) -> None:
    worker_id, headers = await register(api, "ls-key")
    response = await api.client.post(f"/api/workers/{worker_id}/lease", json={}, headers=headers)
    assert response.status_code == 422


async def test_parallel_requests_never_give_one_block_twice(api: Api) -> None:
    agents = [await register(api, f"ls-par-{i}") for i in range(12)]
    await job_with_chunks(api, *range(0, 8000, 1000))  # 8 блоков на 12 агентов
    responses = await asyncio.gather(*(lease(api, wid, h) for wid, h in agents))
    chunk_ids = [r.json()["chunk"]["chunk_id"] for r in responses if r.json()["chunk"] is not None]
    assert len(chunk_ids) == 8 and len(set(chunk_ids)) == 8
    assert sum(1 for r in responses if r.json()["chunk"] is None) == 4
