"""Запуск и возобновление задания (6.05)."""

import pytest
from coordinator_stack import Api
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "s", "range_end": 299, "chunk_size": 100} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def set_status(api: Api, job_id: int, status: str) -> None:
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE jobs SET status = :s WHERE id = :j"), {"s": status, "j": job_id}
        )


async def test_start_runs_a_created_job_and_is_repeatable(api: Api) -> None:
    job_id = await create(api)
    first = await api.client.post(f"/api/jobs/{job_id}/start")
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "running"
    assert body["started_at"] is not None
    again = await api.client.post(f"/api/jobs/{job_id}/start")
    assert again.status_code == 200
    assert again.json()["status"] == "running"


async def test_start_refuses_a_job_that_is_not_new(api: Api) -> None:
    job_id = await create(api)
    await set_status(api, job_id, "paused")
    response = await api.client.post(f"/api/jobs/{job_id}/start")
    assert response.status_code == 409
    assert response.json()["code"] == "invalid_transition"


@pytest.mark.parametrize("status", ["paused", "pausing", "stopped"])
async def test_resume_returns_the_job_to_running(api: Api, status: str) -> None:
    job_id = await create(api)
    await set_status(api, job_id, status)
    response = await api.client.post(f"/api/jobs/{job_id}/resume")
    assert response.status_code == 200
    assert response.json()["status"] == "running"
    assert response.json()["finished_at"] is None


@pytest.mark.parametrize("status", ["completed", "failed", "stopping", "created"])
async def test_resume_is_refused_where_the_table_forbids_it(api: Api, status: str) -> None:
    job_id = await create(api)
    await set_status(api, job_id, status)
    response = await api.client.post(f"/api/jobs/{job_id}/resume")
    assert response.status_code == 409


async def test_unknown_job_is_404(api: Api) -> None:
    assert (await api.client.post("/api/jobs/987654321/start")).status_code == 404
    assert (await api.client.post("/api/jobs/987654321/resume")).status_code == 404
