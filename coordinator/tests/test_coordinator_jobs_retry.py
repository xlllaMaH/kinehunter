"""Повтор ошибочных элементов (6.10)."""

import pytest
from coordinator_stack import Api
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "r", "range_end": 999, "chunk_size": 100, "autostart": True} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def sql(api: Api, query: str, **params: object) -> list[tuple[object, ...]]:
    async with api.app.state.session_factory() as session, session.begin():
        result = await session.execute(text(query), params)
        return [tuple(r) for r in result.all()] if result.returns_rows else []


async def add_items(api: Api, job_id: int, ids: list[int], status: str) -> None:
    await sql(
        api,
        "INSERT INTO items (job_id, external_id, status, attempts, error) "
        "SELECT :j, e, :s, 4, 'boom' FROM unnest(CAST(:ids AS bigint[])) e",
        j=job_id,
        s=status,
        ids=ids,
    )


async def close_chunks(api: Api, job_id: int) -> None:
    await sql(
        api,
        "UPDATE range_chunks SET status = 'done', next_id = \"end\" + 1 WHERE job_id = :j",
        j=job_id,
    )


async def retry(api: Api, job_id: int) -> dict[str, int]:
    response = await api.client.post(f"/api/jobs/{job_id}/items/retry")
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


async def test_failed_items_get_new_chunks_and_go_back_to_pending(api: Api) -> None:
    job_id = await create(api)
    await close_chunks(api, job_id)
    await add_items(api, job_id, [5, 6, 7, 250, 400], "failed")
    await add_items(api, job_id, [8, 9], "not_found")
    result = await retry(api, job_id)
    assert result == {"items_reset": 5, "chunks_created": 3, "chunks_reset": 0, "skipped": 0}
    chunks = await sql(
        api,
        'SELECT start, "end", status FROM range_chunks '
        "WHERE job_id = :j AND status = 'pending' ORDER BY start",
        j=job_id,
    )
    assert chunks == [(5, 7, "pending"), (250, 250, "pending"), (400, 400, "pending")]
    rows = await sql(
        api,
        "SELECT status, attempts, error FROM items WHERE job_id = :j AND external_id IN (5, 8)",
        j=job_id,
    )
    assert sorted(rows) == [("not_found", 4, "boom"), ("pending", 0, None)]  # прочие не тронуты


async def test_a_whole_failed_chunk_is_reset_not_duplicated(api: Api) -> None:
    job_id = await create(api, name="r-chunk")
    await close_chunks(api, job_id)
    await sql(
        api,
        "UPDATE range_chunks SET status = 'failed', attempt = 3 WHERE job_id = :j AND start = 100",
        j=job_id,
    )
    await add_items(api, job_id, list(range(100, 200)), "failed")
    result = await retry(api, job_id)
    assert result["chunks_reset"] == 1
    assert result["chunks_created"] == 0
    assert result["items_reset"] == 100
    assert await sql(
        api, "SELECT status, attempt FROM range_chunks WHERE job_id = :j AND start = 100", j=job_id
    ) == [("pending", 0)]


async def test_a_closed_chunk_made_only_of_failed_ids_is_still_retried(api: Api) -> None:
    job_id = await create(api, name="r-whole")
    await close_chunks(api, job_id)  # блок [100,199] закрыт, но все его id ошибочные
    await add_items(api, job_id, list(range(100, 200)), "failed")
    result = await retry(api, job_id)
    assert result["items_reset"] == 100
    assert result["skipped"] == 0
    assert result["chunks_created"] == 2  # [100,149] и [150,199]: границы отличаются от закрытого


async def test_nothing_to_retry_is_a_quiet_zero(api: Api) -> None:
    job_id = await create(api, name="r-none")
    assert await retry(api, job_id) == {
        "items_reset": 0,
        "chunks_created": 0,
        "chunks_reset": 0,
        "skipped": 0,
    }


async def test_a_second_retry_is_harmless(api: Api) -> None:
    job_id = await create(api, name="r-twice")
    await close_chunks(api, job_id)
    await add_items(api, job_id, [11], "failed")
    await retry(api, job_id)
    again = await retry(api, job_id)  # элемент уже pending: повторять нечего
    assert again["items_reset"] == 0
    assert again["chunks_created"] == 0


@pytest.mark.parametrize("status", ["completed", "failed", "stopping"])
async def test_retry_is_refused_for_a_finished_job(api: Api, status: str) -> None:
    job_id = await create(api, name=f"r-{status}")
    await sql(api, "UPDATE jobs SET status = :s WHERE id = :j", s=status, j=job_id)
    response = await api.client.post(f"/api/jobs/{job_id}/items/retry")
    assert response.status_code == 409


async def test_unknown_job_is_404(api: Api) -> None:
    assert (await api.client.post("/api/jobs/987654321/items/retry")).status_code == 404
