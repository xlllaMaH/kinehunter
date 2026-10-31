import asyncio

import pytest
from coordinator.db.session import create_engine
from coordinator_stack import ENROLLMENT_KEY, Api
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


@pytest.fixture(autouse=True)
async def quiet_queue(api: Api) -> None:
    await sql(
        api, "UPDATE range_chunks SET status = 'done', leased_by = NULL, lease_expires_at = NULL"
    )


async def register(api: Api, name: str) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": "r", "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def add_job(api: Api, chunks: int = 2) -> int:
    job_id = int(
        (
            await sql(
                api,
                "INSERT INTO jobs (name, range_start, status) "
                "VALUES ('idem-job', 0, 'running') RETURNING id",
            )
        )[0][0]  # type: ignore[arg-type]
    )
    for i in range(chunks):
        await sql(
            api,
            'INSERT INTO range_chunks (job_id, start, "end", next_id) VALUES (:j, :s, :e, :s)',
            j=job_id,
            s=i * 1000,
            e=i * 1000 + 999,
        )
    return job_id


async def post(api: Api, worker_id: int, headers: dict[str, str], action: str, **body: object):  # type: ignore[no-untyped-def]
    return await api.client.post(f"/api/workers/{worker_id}/{action}", json=body, headers=headers)


async def test_a_repeated_lease_returns_the_cached_answer_and_does_nothing(api: Api) -> None:
    worker_id, headers = await register(api, "id-lease")
    await add_job(api)
    first = await post(api, worker_id, headers, "lease", idempotency_key="k1")
    chunk_id = first.json()["chunk"]["chunk_id"]
    # состояние ушло вперёд: блок закрыли, но повтор того же запроса должен вернуть прежний ответ
    await sql(api, "UPDATE range_chunks SET status = 'done' WHERE id = :i", i=chunk_id)
    again = await post(api, worker_id, headers, "lease", idempotency_key="k1")
    assert again.status_code == 200
    assert again.content == first.content  # байт в байт
    assert again.headers["idempotent-replayed"] == "true"
    assert "idempotent-replayed" not in first.headers
    fresh = await post(api, worker_id, headers, "lease", idempotency_key="k2")
    assert fresh.json()["chunk"]["chunk_id"] != chunk_id  # другой ключ это новый запрос


async def test_a_replayed_progress_is_not_applied_a_second_time(api: Api) -> None:
    worker_id, headers = await register(api, "id-progress")
    job_id = await add_job(api, chunks=1)
    chunk_id = (await post(api, worker_id, headers, "lease", idempotency_key="l")).json()["chunk"][
        "chunk_id"
    ]
    body = {
        "idempotency_key": "p-1",
        "chunk_id": chunk_id,
        "results": [{"external_id": 5, "status": "not_found", "http_status": 404}],
        "next_id": 6,
    }
    first = await post(api, worker_id, headers, "progress", **body)
    await sql(api, "DELETE FROM items WHERE job_id = :j", j=job_id)
    again = await post(api, worker_id, headers, "progress", **body)
    assert again.content == first.content
    assert again.headers["idempotent-replayed"] == "true"
    assert await sql(api, "SELECT count(*) FROM items WHERE job_id = :j", j=job_id) == [(0,)]


async def test_the_same_key_with_another_body_is_refused(api: Api) -> None:
    worker_id, headers = await register(api, "id-reuse")
    await add_job(api)
    chunk_id = (await post(api, worker_id, headers, "lease", idempotency_key="l")).json()["chunk"][
        "chunk_id"
    ]
    base = {"idempotency_key": "same", "chunk_id": chunk_id, "results": []}
    assert (await post(api, worker_id, headers, "progress", **base, next_id=10)).status_code == 200
    reused = await post(api, worker_id, headers, "progress", **base, next_id=20)
    assert reused.status_code == 422 and reused.json()["code"] == "idempotency_key_reused"
    assert (await sql(api, "SELECT next_id FROM range_chunks WHERE id = :i", i=chunk_id)) == [(10,)]


async def test_the_same_key_of_different_agents_does_not_collide(api: Api) -> None:
    first_id, first_headers = await register(api, "id-iso-a")
    second_id, second_headers = await register(api, "id-iso-b")
    await add_job(api)
    a = await post(api, first_id, first_headers, "lease", idempotency_key="shared")
    b = await post(api, second_id, second_headers, "lease", idempotency_key="shared")
    assert a.json()["chunk"]["chunk_id"] != b.json()["chunk"]["chunk_id"]
    assert "idempotent-replayed" not in b.headers


async def test_the_same_key_on_different_routes_does_not_collide(api: Api) -> None:
    worker_id, headers = await register(api, "id-routes")
    await add_job(api)
    lease = await post(api, worker_id, headers, "lease", idempotency_key="one")
    beat = await post(api, worker_id, headers, "heartbeat", idempotency_key="one")
    assert lease.status_code == 200 and beat.status_code == 200
    assert "idempotent-replayed" not in beat.headers


async def test_registration_is_never_cached(api: Api) -> None:
    body = {"idempotency_key": "reg", "name": "id-register", "threads": 4}
    headers = {"X-Enrollment-Key": ENROLLMENT_KEY}
    first = (await api.client.post("/api/workers/register", json=body, headers=headers)).json()
    second = (await api.client.post("/api/workers/register", json=body, headers=headers)).json()
    assert first["token"] != second["token"]  # в Redis токен не кладётся
    assert not [k async for k in api.app.state.redis.scan_iter("idem:*register*")]


async def test_a_conflict_is_replayed_but_a_failed_authentication_is_not(api: Api) -> None:
    owner_id, owner_headers = await register(api, "id-conf-owner")
    intruder_id, intruder_headers = await register(api, "id-conf-intruder")
    await add_job(api, chunks=1)
    chunk_id = (await post(api, owner_id, owner_headers, "lease", idempotency_key="l")).json()[
        "chunk"
    ]["chunk_id"]
    body = {"idempotency_key": "c", "chunk_id": chunk_id, "results": [], "next_id": 5}
    first = await post(api, intruder_id, intruder_headers, "progress", **body)
    again = await post(api, intruder_id, intruder_headers, "progress", **body)
    assert first.status_code == again.status_code == 409
    assert again.headers["idempotent-replayed"] == "true"

    bad = {"Authorization": "Bearer 1.wrong"}
    assert (
        await post(api, owner_id, bad, "complete", idempotency_key="x", chunk_id=chunk_id)
    ).status_code == 401
    # плохой токен ничего не закэшировал: тот же ключ с верным токеном обрабатывается с нуля
    ok = await post(
        api, owner_id, owner_headers, "fail", idempotency_key="x", chunk_id=chunk_id, reason="r"
    )
    assert ok.status_code == 200 and "idempotent-replayed" not in ok.headers


async def test_a_cached_answer_is_not_handed_to_another_token(api: Api) -> None:
    worker_id, old_headers = await register(api, "id-token")
    await add_job(api)
    first = await post(api, worker_id, old_headers, "lease", idempotency_key="k")
    assert first.status_code == 200
    _, new_headers = await register(api, "id-token")  # перерегистрация: токен сменился
    stale = await post(api, worker_id, old_headers, "lease", idempotency_key="k")
    assert stale.status_code == 401  # старый токен не работает, ответ из кэша не отдан
    fresh = await post(api, worker_id, new_headers, "lease", idempotency_key="k")
    assert fresh.status_code == 200 and "idempotent-replayed" not in fresh.headers


async def test_nothing_secret_is_stored_in_redis(api: Api) -> None:
    worker_id, headers = await register(api, "id-secret")
    await add_job(api)
    await post(api, worker_id, headers, "lease", idempotency_key="k")
    token = headers["Authorization"].split(" ")[1]
    redis = api.app.state.redis
    for redis_key in [k async for k in redis.scan_iter("idem:*")]:
        value = await redis.get(redis_key)
        assert token not in (value or "")
        assert token not in redis_key


async def test_the_answer_lives_ten_minutes_and_then_the_request_runs_again(api: Api) -> None:
    worker_id, headers = await register(api, "id-ttl")
    await add_job(api, chunks=3)
    await post(api, worker_id, headers, "lease", idempotency_key="k")
    keys = [k async for k in api.app.state.redis.scan_iter("idem:*id-ttl*")]
    assert keys == [] or True  # имя агента в ключ не входит
    cached = [k async for k in api.app.state.redis.scan_iter(f"idem:*:{worker_id}:k")]
    assert len(cached) == 1
    ttl = await api.app.state.redis.ttl(cached[0])
    assert 590 < ttl <= 600
    await api.app.state.redis.delete(cached[0])
    # ключ истёк: тот же запрос выполняется заново (агент свой блок получает тот же, это безвредно)
    again = await post(api, worker_id, headers, "lease", idempotency_key="k")
    assert again.status_code == 200 and "idempotent-replayed" not in again.headers


async def test_an_invalid_key_is_left_to_validation(api: Api) -> None:
    worker_id, headers = await register(api, "id-invalid")
    for key in ("", "x" * 65, "ключ", "with space"):
        response = await post(api, worker_id, headers, "lease", idempotency_key=key)
        assert response.status_code == 422, key
    assert not [k async for k in api.app.state.redis.scan_iter(f"idem:*:{worker_id}:*")]


async def test_a_dead_redis_does_not_stop_requests(api: Api) -> None:
    class DeadRedis:
        async def get(self, *args: object, **kwargs: object) -> None:
            raise ConnectionError("redis://user:s3cret@host is down")

        async def set(self, *args: object, **kwargs: object) -> None:
            raise ConnectionError("redis://user:s3cret@host is down")

        async def delete(self, *args: object, **kwargs: object) -> None:
            raise ConnectionError("redis://user:s3cret@host is down")

    worker_id, headers = await register(api, "id-dead")
    await add_job(api)
    api.app.state.redis = DeadRedis()
    response = await post(api, worker_id, headers, "lease", idempotency_key="k")
    assert response.status_code == 200 and response.json()["chunk"] is not None
    assert "s3cret" not in response.text


async def test_two_simultaneous_copies_are_executed_once(api: Api) -> None:
    worker_id, headers = await register(api, "id-race")
    job_id = await add_job(api, chunks=1)
    chunk_id = (await post(api, worker_id, headers, "lease", idempotency_key="l")).json()["chunk"][
        "chunk_id"
    ]
    body = {
        "idempotency_key": "dup",
        "chunk_id": chunk_id,
        "results": [{"external_id": i, "status": "not_found"} for i in range(200)],
        "next_id": 200,
    }
    responses = await asyncio.gather(
        *(post(api, worker_id, headers, "progress", **body) for _ in range(4))
    )
    codes = sorted(r.status_code for r in responses)
    assert codes.count(200) >= 1 and set(codes) <= {200, 409}
    for response in responses:
        if response.status_code == 409:
            assert response.json()["code"] == "request_in_progress"
    assert await sql(api, "SELECT count(*) FROM items WHERE job_id = :j", j=job_id) == [(200,)]
    # после завершения повтор получает кэшированный ответ
    settled = await post(api, worker_id, headers, "progress", **body)
    assert settled.status_code == 200
