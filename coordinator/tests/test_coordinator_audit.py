"""Аудит действий пользователей (6.21)."""

import json

import pytest
from coordinator_stack import PASSWORD, Api, anonymous, make_user, sign_in

pytestmark = pytest.mark.integration


async def audit(api: Api, **params: object) -> list[dict[str, object]]:
    """Записи аудита от администратора, новые первыми."""
    await sign_in(api, "audit-reader", ("admin",))
    response = await api.client.get("/api/audit", params={"limit": 200} | params)  # type: ignore[arg-type]
    assert response.status_code == 200, response.text
    return response.json()["items"]  # type: ignore[no-any-return]


async def test_job_actions_leave_records_with_user_action_target_and_result(api: Api) -> None:
    await sign_in(api, "audit-op", ("operator",))
    job = (await api.client.post("/api/jobs", json={"name": "aud", "range_end": 99})).json()
    jid = job["id"]
    await api.client.post(f"/api/jobs/{jid}/start")
    await api.client.patch(f"/api/jobs/{jid}", json={"limits": {"rps": 3}})
    await api.client.post(f"/api/jobs/{jid}/pause")
    await api.client.post(f"/api/jobs/{jid}/stop")
    rows = [r for r in await audit(api, username="audit-op") if r["target_id"] == str(jid)]
    assert [r["action"] for r in rows] == [
        "job.stop",
        "job.pause",
        "job.update",
        "job.start",
    ]
    assert {r["result"] for r in rows} == {"success"}
    assert {r["username"] for r in rows} == {"audit-op"}
    assert all(r["target_type"] == "job" for r in rows)
    created = [r for r in await audit(api, action="job.create") if r["username"] == "audit-op"]
    assert created and created[0]["result"] == "success"


async def test_a_refused_action_is_recorded_as_denied(api: Api) -> None:
    await sign_in(api, "audit-viewer", ("viewer",))
    assert (await api.client.post("/api/jobs", json={"name": "no"})).status_code == 403
    rows = await audit(api, username="audit-viewer", action="job.create")
    assert [r["result"] for r in rows] == ["denied"]
    assert rows[0]["details"]["status"] == 403  # type: ignore[index]


async def test_an_action_that_failed_validation_is_recorded_as_failure(api: Api) -> None:
    await sign_in(api, "audit-bad", ("operator",))
    assert (
        await api.client.post("/api/jobs", json={"name": "x", "range_start": 9, "range_end": 1})
    ).status_code == 422
    rows = await audit(api, username="audit-bad", action="job.create")
    assert [r["result"] for r in rows] == ["failure"]


async def test_logins_good_and_bad_are_recorded_without_the_password(api: Api) -> None:
    await make_user(api, "audit-login")
    anonymous(api)
    bad = await api.client.post(
        "/api/auth/login", json={"username": "Audit-Login", "password": "wrong wrong wrong"}
    )
    good = await api.client.post(
        "/api/auth/login", json={"username": "audit-login", "password": PASSWORD}
    )
    assert (bad.status_code, good.status_code) == (401, 200)
    rows = await audit(api, username="audit-login")
    assert [(r["action"], r["result"]) for r in rows] == [
        ("auth.login", "success"),
        ("auth.login", "denied"),  # неверный пароль это 401: отказ, а не сбой
    ]
    dump = json.dumps(rows)
    assert PASSWORD not in dump
    assert "wrong wrong wrong" not in dump
    assert good.json()["csrf_token"] not in dump


async def test_an_unknown_user_login_attempt_keeps_the_name_that_was_tried(api: Api) -> None:
    anonymous(api)
    await api.client.post("/api/auth/login", json={"username": "ghost", "password": "whatever 123"})
    rows = await audit(api, username="ghost")
    assert len(rows) == 1
    assert rows[0]["user_id"] is None


async def test_reads_are_not_recorded_but_a_csv_export_is(api: Api) -> None:
    await sign_in(api, "audit-reader2", ("viewer",))
    job_id = await _create_as_admin(api)  # задание создаёт администратор; смотрит viewer
    await sign_in(api, "audit-reader2", ("viewer",))
    await api.client.get(f"/api/jobs/{job_id}")
    await api.client.get(f"/api/jobs/{job_id}/items")
    await api.client.get(f"/api/jobs/{job_id}/items", params={"format": "csv"})
    rows = await audit(api, username="audit-reader2")
    assert [r["action"] for r in rows if r["action"] != "auth.login"] == ["job.export"]


async def _create_as_admin(api: Api) -> int:
    await sign_in(api, "audit-maker", ("admin",))
    return int(
        (await api.client.post("/api/jobs", json={"name": "ro", "range_end": 9})).json()["id"]
    )


async def test_agent_calls_are_not_in_the_user_audit(api: Api) -> None:
    anonymous(api)
    registered = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": "a-1", "name": "audit-agent", "threads": 2},
        headers={"X-Enrollment-Key": "test-enrollment-key"},
    )
    data = registered.json()
    await api.client.post(
        f"/api/workers/{data['worker_id']}/heartbeat",
        json={"idempotency_key": "a-2"},
        headers={"Authorization": f"Bearer {data['token']}"},
    )
    actions = {r["action"] for r in await audit(api)}
    assert not any("workers" in a and "heartbeat" in a for a in actions)
    assert all(r["username"] != "audit-agent" for r in await audit(api))


async def test_worker_management_is_recorded(api: Api) -> None:
    registered = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": "w-1", "name": "audit-worker", "threads": 2},
        headers={"X-Enrollment-Key": "test-enrollment-key"},
    )
    wid = registered.json()["worker_id"]
    await sign_in(api, "audit-admin", ("admin",))
    await api.client.patch(f"/api/workers/{wid}", json={"threads": 5})
    await api.client.post(f"/api/workers/{wid}/rotate-token")
    rows = await audit(api, username="audit-admin")
    assert [r["action"] for r in rows if r["target_id"] == str(wid)] == [
        "worker.rotate_token",
        "worker.update",
    ]


async def test_only_an_admin_reads_the_audit_and_filters_work(api: Api) -> None:
    await sign_in(api, "audit-nosy", ("operator",))
    assert (await api.client.get("/api/audit")).status_code == 403
    anonymous(api)
    assert (await api.client.get("/api/audit")).status_code == 401
    rows = await audit(api, result="denied")
    assert all(r["result"] == "denied" for r in rows)
    assert (await api.client.get("/api/audit", params={"limit": 0})).status_code == 422
