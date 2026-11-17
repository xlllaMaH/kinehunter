"""Список заданий и карточка с прогрессом (6.03)."""

import pytest
from coordinator_stack import Api
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> dict[str, object]:
    payload = {"name": "j", "range_start": 0, "range_end": 299, "chunk_size": 100} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return response.json()  # type: ignore[no-any-return]


async def test_card_shows_range_progress_and_chunks(api: Api) -> None:
    job = await create(api, name="card")
    async with api.app.state.session_factory() as session, session.begin():
        # первый блок закрыт, во втором обработана половина
        await session.execute(
            text(
                "UPDATE range_chunks SET status = 'done', next_id = \"end\" + 1 "
                "WHERE job_id = :j AND start = 0"
            ),
            {"j": job["id"]},
        )
        await session.execute(
            text("UPDATE range_chunks SET next_id = 150 WHERE job_id = :j AND start = 100"),
            {"j": job["id"]},
        )
        await session.execute(
            text(
                "INSERT INTO items (job_id, external_id, status) VALUES "
                "(:j, 1, 'found'), (:j, 2, 'not_found'), (:j, 3, 'not_found')"
            ),
            {"j": job["id"]},
        )
    response = await api.client.get(f"/api/jobs/{job['id']}")
    assert response.status_code == 200
    progress = response.json()["progress"]
    assert progress["ids_total"] == 300
    assert progress["ids_processed"] == 150
    assert progress["percent"] == 50.0
    assert progress["chunks"] == {"done": 1, "pending": 2}
    assert progress["items"] == {"found": 1, "not_found": 2}


async def test_infinite_job_has_no_total_or_percent(api: Api) -> None:
    job = await create(api, name="inf", range_end=None, first_chunks=2)
    progress = (await api.client.get(f"/api/jobs/{job['id']}")).json()["progress"]
    assert progress["ids_total"] is None
    assert progress["percent"] is None
    assert progress["chunks"] == {"pending": 2}


async def test_list_is_newest_first_with_filter_and_pages(api: Api) -> None:
    first = await create(api, name="list-1")
    second = await create(api, name="list-2", autostart=True)
    third = await create(api, name="list-3")

    everything = (await api.client.get("/api/jobs", params={"limit": 200})).json()
    ids = [j["id"] for j in everything["items"]]
    assert ids.index(third["id"]) < ids.index(second["id"]) < ids.index(first["id"])
    assert everything["total"] >= 3

    running = (await api.client.get("/api/jobs", params={"status": "running"})).json()
    assert second["id"] in [j["id"] for j in running["items"]]
    assert all(j["status"] == "running" for j in running["items"])

    page = (await api.client.get("/api/jobs", params={"limit": 1, "offset": 1})).json()
    assert len(page["items"]) == 1
    assert (page["limit"], page["offset"]) == (1, 1)


async def test_bad_query_and_unknown_job(api: Api) -> None:
    assert (await api.client.get("/api/jobs", params={"status": "nope"})).status_code == 422
    assert (await api.client.get("/api/jobs", params={"limit": 0})).status_code == 422
    missing = await api.client.get("/api/jobs/987654321")
    assert missing.status_code == 404
    assert missing.json()["code"] == "job_not_found"
