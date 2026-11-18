import asyncio
from datetime import UTC, datetime

import pytest
from coordinator.db.session import create_engine
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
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
    """Блоки от других тестов файла не мешают: lease выдаст блок именно этого теста."""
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


async def leased(api: Api, name: str, start: int = 0) -> tuple[int, dict[str, str], int, int]:
    """Агент с одним арендованным блоком [start, start + 999]: (worker, headers, chunk, job)."""
    worker_id, headers = await register(api, name)
    job_id = int(
        (
            await sql(
                api,
                "INSERT INTO jobs (name, range_start, status) "
                "VALUES ('pr-job', 0, 'running') RETURNING id",
            )
        )[0][0]  # type: ignore[arg-type]
    )
    await sql(
        api,
        'INSERT INTO range_chunks (job_id, start, "end", next_id) VALUES (:j, :s, :e, :s)',
        j=job_id,
        s=start,
        e=start + 999,
    )
    response = await api.client.post(
        f"/api/workers/{worker_id}/lease", json={"idempotency_key": "l"}, headers=headers
    )
    chunk_id = response.json()["chunk"]["chunk_id"]
    return worker_id, headers, chunk_id, job_id


def result(external_id: int, status: str = "not_found", **fields: object) -> dict[str, object]:
    return {"external_id": external_id, "status": status} | fields


async def progress(api: Api, worker_id: int, headers: dict[str, str], chunk_id: int, **over):  # type: ignore[no-untyped-def]
    body = {
        "idempotency_key": fresh_key(),
        "chunk_id": chunk_id,
        "results": [],
        "next_id": 0,
    } | over
    return await api.client.post(f"/api/workers/{worker_id}/progress", json=body, headers=headers)


async def stored_items(api: Api, job_id: int) -> dict[int, tuple[object, ...]]:
    rows = await sql(
        api,
        "SELECT external_id, status, http_status FROM items WHERE job_id = :j",
        j=job_id,
    )
    return {int(r[0]): r[1:] for r in rows}  # type: ignore[call-overload]


async def chunk_row(api: Api, chunk_id: int) -> tuple[object, ...]:
    return (
        await sql(
            api,
            "SELECT next_id, status, leased_by, lease_expires_at FROM range_chunks WHERE id = :i",
            i=chunk_id,
        )
    )[0]


async def test_progress_returns_item_ids_of_the_found_results_only_and_again_on_a_repeat(
    api: Api,
) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-item-ids")
    batch = {"results": [result(0), result(1, "found"), result(2, "found")], "next_id": 3}
    first = (await progress(api, worker_id, headers, chunk_id, **batch)).json()
    stored = {
        int(r[0]): int(r[1])  # type: ignore[call-overload]
        for r in await sql(api, "SELECT external_id, id FROM items WHERE job_id = :j", j=job_id)
    }
    assert first["item_ids"] == {"1": stored[1], "2": stored[2]}
    # новый ключ идемпотентности, те же результаты: строки не менялись, id всё равно возвращаются
    again = (await progress(api, worker_id, headers, chunk_id, **batch)).json()
    assert again["item_ids"] == first["item_ids"]


async def test_results_and_next_id_are_stored_and_the_lease_is_extended(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-ok")
    await sql(
        api,
        "UPDATE range_chunks SET lease_expires_at = clock_timestamp() + interval '2 seconds' "
        "WHERE id = :i",
        i=chunk_id,
    )
    response = await progress(
        api,
        worker_id,
        headers,
        chunk_id,
        results=[
            result(0, http_status=404),
            result(1, "found", http_status=200),
            result(2, "forbidden"),
        ],
        next_id=3,
    )
    assert response.status_code == 200
    assert response.json()["ok"] is True
    until = datetime.fromisoformat(response.json()["lease_until"])
    assert (until - datetime.now(UTC)).total_seconds() > 20
    assert await stored_items(api, job_id) == {
        0: ("not_found", 404),
        1: ("found", 200),
        2: ("forbidden", None),
    }
    next_id, status, owner, _ = await chunk_row(api, chunk_id)
    assert (next_id, status, owner) == (3, "leased", worker_id)


async def test_found_pages_keep_their_metadata(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-meta")
    await progress(
        api,
        worker_id,
        headers,
        chunk_id,
        results=[
            result(
                5,
                "found",
                title="Название\x00 урока",
                page_url="http://mock/5",
                file_url="http://mock/5/f.mp4",
                poster_url="http://mock/posters/5.jpg",
                size=10,
            )
        ],
        next_id=6,
    )
    rows = await sql(
        api,
        "SELECT m.title, m.page_url, m.file_url, m.size, m.poster_url FROM media_metadata m "
        "JOIN items i ON i.id = m.item_id WHERE i.job_id = :j",
        j=job_id,
    )
    assert rows == [
        ("Название урока", "http://mock/5", "http://mock/5/f.mp4", 10, "http://mock/posters/5.jpg")
    ]


async def test_a_repeated_batch_changes_nothing(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-repeat")
    batch = {"results": [result(0, http_status=404), result(1, "found")], "next_id": 2}
    first = await progress(api, worker_id, headers, chunk_id, **batch)
    items_before = await stored_items(api, job_id)
    second = await progress(api, worker_id, headers, chunk_id, **batch)
    assert (first.status_code, second.status_code) == (200, 200)
    assert await stored_items(api, job_id) == items_before
    assert (await chunk_row(api, chunk_id))[0] == 2


async def test_a_stale_progress_does_not_move_next_id_back_or_roll_a_status_back(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-stale")
    await progress(api, worker_id, headers, chunk_id, results=[result(0, "not_found")], next_id=500)
    late = await progress(
        api, worker_id, headers, chunk_id, results=[result(0, "rate_limited")], next_id=100
    )
    assert late.status_code == 200
    assert (await chunk_row(api, chunk_id))[0] == 500
    assert (await stored_items(api, job_id))[0][0] == "not_found"


async def test_next_id_may_reach_the_end_of_the_block(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "pg-end", start=2000)
    response = await progress(api, worker_id, headers, chunk_id, next_id=3000)
    assert response.status_code == 200
    assert (await chunk_row(api, chunk_id))[0] == 3000


@pytest.mark.parametrize("next_id", [1999, 3001])
async def test_next_id_outside_the_block_is_rejected(api: Api, next_id: int) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, f"pg-bad-next-{next_id}", start=2000)
    response = await progress(api, worker_id, headers, chunk_id, next_id=next_id)
    assert response.status_code == 422
    assert response.json()["code"] == "next_id_out_of_range"
    assert (await chunk_row(api, chunk_id))[0] == 2000


async def test_a_result_outside_the_block_rejects_the_whole_batch(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-outside")
    response = await progress(
        api,
        worker_id,
        headers,
        chunk_id,
        results=[result(10), result(5000)],  # 5000 лежит за блоком [0, 999]
        next_id=11,
    )
    assert response.status_code == 422
    assert response.json()["code"] == "result_outside_chunk"
    assert await stored_items(api, job_id) == {}  # ни годный результат, ни next_id не сохранились
    assert (await chunk_row(api, chunk_id))[0] == 0


async def test_someone_elses_block_is_a_conflict_and_nothing_is_written(api: Api) -> None:
    owner_id, _, chunk_id, job_id = await leased(api, "pg-owner")
    intruder_id, intruder_headers = await register(api, "pg-intruder")
    response = await progress(
        api, intruder_id, intruder_headers, chunk_id, results=[result(0)], next_id=500
    )
    assert response.status_code == 409
    assert response.json()["code"] == "chunk_not_owned"
    assert await stored_items(api, job_id) == {}
    assert (await chunk_row(api, chunk_id))[0] == 0
    assert owner_id != intruder_id


async def test_after_a_takeover_the_old_owner_gets_a_conflict(api: Api) -> None:
    old_id, old_headers, chunk_id, job_id = await leased(api, "pg-old")
    new_id, new_headers = await register(api, "pg-new")
    await sql(
        api,
        "UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = :i",
        i=chunk_id,
    )
    taken = await api.client.post(
        f"/api/workers/{new_id}/lease", json={"idempotency_key": "l"}, headers=new_headers
    )
    assert taken.json()["chunk"]["chunk_id"] == chunk_id
    stale = await progress(api, old_id, old_headers, chunk_id, results=[result(0)], next_id=10)
    assert stale.status_code == 409
    fresh = await progress(api, new_id, new_headers, chunk_id, results=[result(0)], next_id=10)
    assert fresh.status_code == 200
    assert (await chunk_row(api, chunk_id))[2] == new_id
    assert len(await stored_items(api, job_id)) == 1


async def test_an_expired_lease_nobody_took_still_accepts_progress(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "pg-late")
    await sql(
        api,
        "UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '40 seconds' "
        "WHERE id = :i",
        i=chunk_id,
    )
    response = await progress(api, worker_id, headers, chunk_id, results=[result(0)], next_id=1)
    assert response.status_code == 200
    expires = (await chunk_row(api, chunk_id))[3]
    assert isinstance(expires, datetime) and expires > datetime.now(UTC)


@pytest.mark.parametrize("status", ["done", "failed", "pending"])
async def test_a_block_that_is_no_longer_leased_is_a_conflict(api: Api, status: str) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, f"pg-{status}")
    await sql(
        api,
        "UPDATE range_chunks SET status = :s, leased_by = NULL, lease_expires_at = NULL "
        "WHERE id = :i",
        s=status,
        i=chunk_id,
    )
    assert (await progress(api, worker_id, headers, chunk_id, next_id=5)).status_code == 409


async def test_an_unknown_block_is_a_conflict(api: Api) -> None:
    worker_id, headers = await register(api, "pg-unknown")
    assert (await progress(api, worker_id, headers, 987654321)).status_code == 409


async def test_a_full_batch_of_500_results_is_accepted(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-500")
    results = [result(i, "not_found", http_status=404) for i in range(500)]
    response = await progress(api, worker_id, headers, chunk_id, results=results, next_id=500)
    assert response.status_code == 200
    assert len(await stored_items(api, job_id)) == 500


async def test_a_batch_over_the_limit_is_rejected(api: Api) -> None:
    worker_id, headers, chunk_id, _ = await leased(api, "pg-501")
    results = [result(i % 999) for i in range(501)]
    assert (await progress(api, worker_id, headers, chunk_id, results=results)).status_code == 422


async def test_the_route_needs_the_token_of_the_same_agent(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-auth")
    other_id, other_headers = await register(api, "pg-auth-other")
    assert (await progress(api, worker_id, {}, chunk_id, results=[result(0)])).status_code == 401
    forged = await progress(api, worker_id, other_headers, chunk_id, results=[result(0)])
    assert forged.status_code == 403
    assert await stored_items(api, job_id) == {}
    assert other_id != worker_id and headers != other_headers


async def test_parallel_progress_calls_of_one_block_keep_the_data_consistent(api: Api) -> None:
    worker_id, headers, chunk_id, job_id = await leased(api, "pg-parallel")
    batches = [
        progress(
            api,
            worker_id,
            headers,
            chunk_id,
            results=[result(i, "not_found", http_status=404) for i in range(start, start + 50)],
            next_id=start + 50,
            idempotency_key=f"batch-{start}",
        )
        for start in range(0, 500, 50)
    ]
    responses = await asyncio.gather(*batches)
    assert all(r.status_code == 200 for r in responses)
    assert len(await stored_items(api, job_id)) == 500
    assert (await chunk_row(api, chunk_id))[0] == 500  # максимум, а не последняя дошедшая пачка
