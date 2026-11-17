"""Удаление заданий: только admin, только неактивные, вместе с записями задания."""

import pytest
from coordinator_stack import Api, sign_in
from sqlalchemy import text

pytestmark = pytest.mark.integration

BODY = {"name": "to-delete", "range_end": 299, "chunk_size": 100}


async def make(api: Api, **over: object) -> int:
    response = await api.client.post("/api/jobs", json=BODY | over)
    assert response.status_code == 201, response.text
    return int(response.json()["id"])


async def count(api: Api, query: str, **params: object) -> int:
    async with api.app.state.session_factory() as session, session.begin():
        return int(await session.scalar(text(query), params) or 0)


async def test_an_admin_deletes_an_inactive_job_with_everything_attached(api: Api) -> None:
    await sign_in(api, "del-admin", ("admin",))
    job_id = await make(api)  # created: ещё не запускалось
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO items (job_id, external_id, status, attempts) "
                "VALUES (:j, 5, 'found', 0), (:j, 6, 'failed', 3)"
            ),
            {"j": job_id},
        )
    await api.client.post(f"/api/jobs/{job_id}/start")
    await api.client.post(f"/api/jobs/{job_id}/stop")  # running -> stopped (блоков в аренде нет)
    assert (await api.client.get(f"/api/jobs/{job_id}")).json()["status"] == "stopped"
    assert await count(api, "SELECT count(*) FROM range_chunks WHERE job_id = :j", j=job_id) > 0
    assert await count(api, "SELECT count(*) FROM events WHERE job_id = :j", j=job_id) > 0

    response = await api.client.delete(f"/api/jobs/{job_id}")
    assert response.status_code == 204

    assert (await api.client.get(f"/api/jobs/{job_id}")).status_code == 404
    for table in ("range_chunks", "items", "events", "job_workers"):
        assert await count(api, f"SELECT count(*) FROM {table} WHERE job_id = :j", j=job_id) == 0
    listing = (await api.client.get("/api/jobs", params={"limit": 200})).json()["items"]
    assert job_id not in [j["id"] for j in listing]


async def test_a_created_job_can_be_deleted_too(api: Api) -> None:
    await sign_in(api, "del-admin-2", ("admin",))
    job_id = await make(api, name="never-started")
    assert (await api.client.delete(f"/api/jobs/{job_id}")).status_code == 204


@pytest.mark.parametrize("action", ["start", "pause"])
async def test_an_active_job_cannot_be_deleted(api: Api, action: str) -> None:
    await sign_in(api, "del-admin-3", ("admin",))
    job_id = await make(api, name=f"active-{action}", autostart=True)
    if action == "pause":
        await api.client.post(f"/api/jobs/{job_id}/pause")
    response = await api.client.delete(f"/api/jobs/{job_id}")
    assert response.status_code == 409
    assert response.json()["code"] == "job_not_deletable"
    assert (await api.client.get(f"/api/jobs/{job_id}")).status_code == 200  # задание цело


async def test_deleting_a_missing_job_is_404(api: Api) -> None:
    await sign_in(api, "del-admin-4", ("admin",))
    response = await api.client.delete("/api/jobs/999999")
    assert response.status_code == 404
    assert response.json()["code"] == "job_not_found"


@pytest.mark.parametrize("role", ["operator", "viewer"])
async def test_only_an_admin_may_delete(api: Api, role: str) -> None:
    await sign_in(api, f"del-maker-{role}", ("admin",))
    job_id = await make(api, name=f"keep-{role}")
    await sign_in(api, f"del-{role}", (role,))
    response = await api.client.delete(f"/api/jobs/{job_id}")
    assert response.status_code == 403
    await sign_in(api, f"del-check-{role}", ("viewer",))
    assert (await api.client.get(f"/api/jobs/{job_id}")).status_code == 200


async def test_the_deletion_is_written_to_the_audit_log(api: Api) -> None:
    await sign_in(api, "del-admin-5", ("admin",))
    job_id = await make(api, name="audited")
    assert (await api.client.delete(f"/api/jobs/{job_id}")).status_code == 204
    rows = (await api.client.get("/api/audit", params={"action": "job.delete"})).json()["items"]
    assert any(r["target_id"] == str(job_id) and r["result"] == "success" for r in rows)
