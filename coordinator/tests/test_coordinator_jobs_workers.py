"""Подключение и снятие агента у задания на ходу (6.13)."""

import pytest
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def register(api: Api, name: str) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": fresh_key(), "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def create(api: Api, **over: object) -> int:
    payload = {"name": "w", "range_end": 399, "chunk_size": 100, "autostart": True} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def only_job(api: Api, job_id: int) -> None:
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE jobs SET status = 'stopped' WHERE id <> :j AND status = 'running'"),
            {"j": job_id},
        )


async def post(api: Api, wid: int, headers: dict[str, str], path: str, **body: object):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{wid}/{path}", json={"idempotency_key": fresh_key()} | body, headers=headers
    )


async def test_assign_makes_the_job_closed_to_other_agents(api: Api) -> None:
    mine, my_headers = await register(api, "jw-mine")
    other, other_headers = await register(api, "jw-other")
    job_id = await create(api)
    await only_job(api, job_id)
    response = await api.client.post(f"/api/jobs/{job_id}/workers/{mine}", json={"threads": 3})
    assert response.status_code == 200
    assert response.json()["workers"] == [{"worker_id": mine, "threads": 3}]
    assert (await post(api, other, other_headers, "lease")).json()["chunk"] is None
    assert (await post(api, mine, my_headers, "lease")).json()["chunk"] is not None


async def test_assign_again_changes_the_threads(api: Api) -> None:
    wid, _ = await register(api, "jw-threads")
    job_id = await create(api, name="w-t", autostart=False)
    await api.client.post(f"/api/jobs/{job_id}/workers/{wid}", json={"threads": 3})
    again = await api.client.post(f"/api/jobs/{job_id}/workers/{wid}", json={"threads": 8})
    assert again.json()["workers"] == [{"worker_id": wid, "threads": 8}]
    bare = await api.client.post(f"/api/jobs/{job_id}/workers/{wid}")
    assert bare.json()["workers"] == [{"worker_id": wid, "threads": None}]


async def test_unassigning_cancels_the_block_of_that_agent(api: Api) -> None:
    keep, _ = await register(api, "jw-keep")
    drop, drop_headers = await register(api, "jw-drop")
    job_id = await create(api, name="w-drop")
    await only_job(api, job_id)
    await api.client.post(f"/api/jobs/{job_id}/workers/{keep}")
    await api.client.post(f"/api/jobs/{job_id}/workers/{drop}")
    chunk = (await post(api, drop, drop_headers, "lease")).json()["chunk"]
    assert chunk is not None
    assert (await post(api, drop, drop_headers, "heartbeat")).json()["commands"] == []

    removed = await api.client.delete(f"/api/jobs/{job_id}/workers/{drop}")
    assert removed.status_code == 200
    assert [w["worker_id"] for w in removed.json()["workers"]] == [keep]
    assert "cancel" in (await post(api, drop, drop_headers, "heartbeat")).json()["commands"]
    # агент бросает блок: он возвращается в очередь и достанется оставшемуся
    await post(
        api, drop, drop_headers, "fail", chunk_id=chunk["chunk_id"], reason="c", cancelled=True
    )
    assert (await post(api, drop, drop_headers, "heartbeat")).json()["commands"] == []
    assert (await post(api, drop, drop_headers, "lease")).json()["chunk"] is None


async def test_the_last_agent_cannot_be_removed(api: Api) -> None:
    wid, _ = await register(api, "jw-last")
    job_id = await create(api, name="w-last", autostart=False)
    await api.client.post(f"/api/jobs/{job_id}/workers/{wid}")
    response = await api.client.delete(f"/api/jobs/{job_id}/workers/{wid}")
    assert response.status_code == 409
    assert response.json()["code"] == "invalid_transition"


async def test_errors(api: Api) -> None:
    wid, _ = await register(api, "jw-err")
    other, _ = await register(api, "jw-err2")
    job_id = await create(api, name="w-err", autostart=False)
    await api.client.post(f"/api/jobs/{job_id}/workers/{wid}")
    assert (await api.client.post("/api/jobs/987654/workers/1")).status_code == 404
    assert (await api.client.post(f"/api/jobs/{job_id}/workers/987654")).status_code == 422
    assert (
        await api.client.post(f"/api/jobs/{job_id}/workers/{wid}", json={"threads": 0})
    ).status_code == 422
    assert (await api.client.delete(f"/api/jobs/{job_id}/workers/{other}")).status_code == 404
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE jobs SET status = 'completed' WHERE id = :j"), {"j": job_id}
        )
    assert (await api.client.post(f"/api/jobs/{job_id}/workers/{other}")).status_code == 409
