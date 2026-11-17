"""Лимиты и потоки задания на ходу (6.04): PATCH и действие в ответе на heartbeat."""

import pytest
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def register(api: Api, name: str, threads: int = 4) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": fresh_key(), "name": name, "threads": threads},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def create(api: Api, **over: object) -> dict[str, object]:
    payload = {"name": "j", "range_end": 999, "chunk_size": 100, "autostart": True} | over
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 201, response.text
    return response.json()  # type: ignore[no-any-return]


async def only_job(api: Api, job_id: object) -> None:
    """Остальные задания модуля остановлены: lease берёт самое раннее, а оно должно быть нашим."""
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE jobs SET status = 'stopped' WHERE id <> :j AND status = 'running'"),
            {"j": job_id},
        )


async def heartbeat(api: Api, wid: int, headers: dict[str, str]) -> dict[str, object]:
    response = await api.client.post(
        f"/api/workers/{wid}/heartbeat", json={"idempotency_key": fresh_key()}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


async def lease(api: Api, wid: int, headers: dict[str, str]) -> None:
    response = await api.client.post(
        f"/api/workers/{wid}/lease", json={"idempotency_key": fresh_key()}, headers=headers
    )
    assert response.json()["chunk"] is not None, response.text


async def test_patch_merges_limits_and_null_clears_one(api: Api) -> None:
    job = await create(api, limits={"rps": 5, "threads": 8})
    url = f"/api/jobs/{job['id']}"
    changed = (await api.client.patch(url, json={"limits": {"rps": 7}})).json()
    assert changed["limits"] == {
        "rps": 7.0,
        "threads": 8,
        "max_runtime_s": None,
        "max_ids": None,
        "max_missing_in_a_row": None,
    }
    cleared = (await api.client.patch(url, json={"limits": {"threads": None}})).json()
    assert cleared["limits"]["threads"] is None
    assert cleared["limits"]["rps"] == 7.0
    renamed = (await api.client.patch(url, json={"name": "renamed"})).json()
    assert renamed["name"] == "renamed"


async def test_patch_refuses_bad_values_unknown_jobs_and_finished_jobs(api: Api) -> None:
    job = await create(api)
    url = f"/api/jobs/{job['id']}"
    assert (await api.client.patch(url, json={"limits": {"rps": 100000}})).status_code == 422
    assert (await api.client.patch(url, json={"limits": {"rps": 0}})).status_code == 422
    assert (await api.client.patch(url, json={"limits": {"x": 1}})).status_code == 422
    assert (await api.client.patch("/api/jobs/987654321", json={"name": "a"})).status_code == 404
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE jobs SET status = 'completed' WHERE id = :j"), {"j": job["id"]}
        )
    done = await api.client.patch(url, json={"name": "late"})
    assert done.status_code == 409
    assert done.json()["code"] == "job_state_conflict"


async def test_new_limits_reach_the_agent_in_the_heartbeat(api: Api) -> None:
    wid, headers = await register(api, "patch-agent", threads=4)
    job = await create(api, limits={"threads": 7, "rps": 6})
    await only_job(api, job["id"])
    await lease(api, wid, headers)
    beat = await heartbeat(api, wid, headers)
    assert beat["threads"] == 7  # общие потоки задания важнее собственных потоков агента
    assert 0 < float(beat["rps_quota"]) <= 6  # type: ignore[arg-type]

    await api.client.patch(f"/api/jobs/{job['id']}", json={"limits": {"threads": 11, "rps": 2}})
    beat = await heartbeat(api, wid, headers)
    assert beat["threads"] == 11
    assert float(beat["rps_quota"]) <= 2  # type: ignore[arg-type]

    await api.client.patch(f"/api/jobs/{job['id']}", json={"limits": {"threads": None}})
    assert (await heartbeat(api, wid, headers))["threads"] == 4


async def test_individual_threads_beat_the_job_wide_threads(api: Api) -> None:
    wid, headers = await register(api, "own-threads-agent", threads=4)
    job = await create(
        api, limits={"threads": 7}, workers=[{"worker_id": wid, "threads": 9}], name="own"
    )
    await only_job(api, job["id"])
    await lease(api, wid, headers)
    assert (await heartbeat(api, wid, headers))["threads"] == 9
