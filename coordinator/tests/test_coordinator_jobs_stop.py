"""Жёсткая остановка (6.07): cancel в heartbeat, блок возвращается с сохранённым next_id."""

import pytest
from coordinator.background.lifecycle import tick_once
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "st", "range_end": 299, "chunk_size": 100, "autostart": True} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def sql(api: Api, query: str, **params: object) -> None:
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(text(query), params)


async def register(api: Api, name: str) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": fresh_key(), "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def post(api: Api, wid: int, headers: dict[str, str], path: str, **body: object):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{wid}/{path}", json={"idempotency_key": fresh_key()} | body, headers=headers
    )


async def status_of(api: Api, job_id: int) -> str:
    return str((await api.client.get(f"/api/jobs/{job_id}")).json()["status"])


async def test_stop_cancels_the_chunk_and_resume_continues_from_next_id(api: Api) -> None:
    job_id = await create(api)
    await sql(api, "UPDATE jobs SET status = 'stopped' WHERE id <> :j", j=job_id)
    wid, headers = await register(api, "stop-agent")
    chunk = (await post(api, wid, headers, "lease")).json()["chunk"]
    await post(api, wid, headers, "progress", chunk_id=chunk["chunk_id"], results=[], next_id=40)

    stopping = await api.client.post(f"/api/jobs/{job_id}/stop")
    assert stopping.json()["status"] == "stopping"

    beat = (await post(api, wid, headers, "heartbeat")).json()
    assert "cancel" in beat["commands"]

    # агент бросает блок по команде: попытка не тратится, next_id сохраняется
    failed = await post(
        api, wid, headers, "fail", chunk_id=chunk["chunk_id"], reason="cancelled", cancelled=True
    )
    assert failed.status_code == 200
    await tick_once(api.app.state.session_factory)
    assert await status_of(api, job_id) == "stopped"

    assert (await api.client.post(f"/api/jobs/{job_id}/resume")).json()["status"] == "running"
    again = (await post(api, wid, headers, "lease")).json()["chunk"]
    assert again["chunk_id"] == chunk["chunk_id"]
    assert again["next_id"] == 40
    assert (await post(api, wid, headers, "heartbeat")).json()["commands"] == []


async def test_stop_without_leased_chunks_is_immediate_and_repeatable(api: Api) -> None:
    job_id = await create(api)
    stopped = await api.client.post(f"/api/jobs/{job_id}/stop")
    assert stopped.json()["status"] == "stopped"
    assert stopped.json()["finished_at"] is not None
    assert (await api.client.post(f"/api/jobs/{job_id}/stop")).json()["status"] == "stopped"


async def test_a_job_that_was_never_started_can_be_stopped(api: Api) -> None:
    job_id = await create(api, autostart=False)
    assert (await api.client.post(f"/api/jobs/{job_id}/stop")).json()["status"] == "stopped"


async def test_a_paused_job_can_be_stopped(api: Api) -> None:
    job_id = await create(api)
    await api.client.post(f"/api/jobs/{job_id}/pause")
    assert (await api.client.post(f"/api/jobs/{job_id}/stop")).json()["status"] == "stopped"


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_a_finished_job_cannot_be_stopped(api: Api, status: str) -> None:
    job_id = await create(api)
    await sql(api, "UPDATE jobs SET status = :s WHERE id = :j", s=status, j=job_id)
    assert (await api.client.post(f"/api/jobs/{job_id}/stop")).status_code == 409


async def test_stop_of_an_unknown_job_is_404(api: Api) -> None:
    assert (await api.client.post("/api/jobs/987654321/stop")).status_code == 404
