"""Мягкая пауза (6.06): новые блоки не выдаются, идущие дорабатываются, затем paused."""

import pytest
from coordinator.background.lifecycle import tick_once
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def create(api: Api, **over: object) -> int:
    payload = {"name": "p", "range_end": 299, "chunk_size": 100, "autostart": True} | over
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


async def lease(api: Api, wid: int, headers: dict[str, str]) -> dict[str, object] | None:
    response = await api.client.post(
        f"/api/workers/{wid}/lease", json={"idempotency_key": fresh_key()}, headers=headers
    )
    return response.json()["chunk"]  # type: ignore[no-any-return]


async def status_of(api: Api, job_id: int) -> str:
    return str((await api.client.get(f"/api/jobs/{job_id}")).json()["status"])


async def test_pause_without_running_chunks_is_immediate(api: Api) -> None:
    job_id = await create(api)
    response = await api.client.post(f"/api/jobs/{job_id}/pause")
    assert response.status_code == 200
    assert response.json()["status"] == "paused"
    repeat = await api.client.post(f"/api/jobs/{job_id}/pause")
    assert repeat.status_code == 200
    assert repeat.json()["status"] == "paused"


async def test_pause_waits_for_running_chunks_then_settles(api: Api) -> None:
    job_id = await create(api, name="p-wait")
    await sql(api, "UPDATE jobs SET status = 'stopped' WHERE id <> :j", j=job_id)
    wid, headers = await register(api, "pause-agent")
    chunk = await lease(api, wid, headers)
    assert chunk is not None

    paused = await api.client.post(f"/api/jobs/{job_id}/pause")
    assert paused.json()["status"] == "pausing"
    # пока блок в аренде, задание не paused, даже после фонового прохода
    await tick_once(api.app.state.session_factory)
    assert await status_of(api, job_id) == "pausing"

    # новые блоки не выдаются
    other, other_headers = await register(api, "pause-agent-2")
    assert await lease(api, other, other_headers) is None

    # агент закончил блок: проход доводит задание до paused
    await sql(
        api,
        "UPDATE range_chunks SET status = 'done', next_id = \"end\" + 1, lease_expires_at = NULL "
        "WHERE id = :c",
        c=chunk["chunk_id"],
    )
    await tick_once(api.app.state.session_factory)
    assert await status_of(api, job_id) == "paused"
    assert await lease(api, other, other_headers) is None


async def test_resume_after_pause_gives_blocks_again(api: Api) -> None:
    job_id = await create(api, name="p-resume")
    await sql(api, "UPDATE jobs SET status = 'stopped' WHERE id <> :j", j=job_id)
    await api.client.post(f"/api/jobs/{job_id}/pause")
    wid, headers = await register(api, "resume-agent")
    assert await lease(api, wid, headers) is None
    await api.client.post(f"/api/jobs/{job_id}/resume")
    chunk = await lease(api, wid, headers)
    assert chunk is not None


@pytest.mark.parametrize("status", ["created", "completed", "failed", "stopped"])
async def test_pause_is_refused_where_the_table_forbids_it(api: Api, status: str) -> None:
    job_id = await create(api, autostart=False)
    await sql(api, "UPDATE jobs SET status = :s WHERE id = :j", s=status, j=job_id)
    response = await api.client.post(f"/api/jobs/{job_id}/pause")
    assert response.status_code == 409


async def test_pause_of_an_unknown_job_is_404(api: Api) -> None:
    assert (await api.client.post("/api/jobs/987654321/pause")).status_code == 404
