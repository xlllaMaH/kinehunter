"""Доступ к заданиям по ролям (6.25): viewer не может создавать задания."""

import pytest
from coordinator_stack import Api, anonymous, sign_in

pytestmark = pytest.mark.integration

BODY = {"name": "access", "range_end": 99, "chunk_size": 50}


async def names(api: Api) -> list[str]:
    response = await api.client.get("/api/jobs", params={"limit": 200})
    return [j["name"] for j in response.json()["items"]]


async def test_a_viewer_cannot_create_a_job(api: Api) -> None:
    await sign_in(api, "acc-viewer", ("viewer",))
    response = await api.client.post("/api/jobs", json=BODY | {"name": "by-viewer"})
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
    assert "by-viewer" not in await names(api)  # задание не создано


@pytest.mark.parametrize("action", ["start", "pause", "resume", "stop"])
async def test_a_viewer_cannot_control_jobs_either(api: Api, action: str) -> None:
    await sign_in(api, "acc-maker", ("operator",))
    job_id = (await api.client.post("/api/jobs", json=BODY | {"autostart": True})).json()["id"]
    await sign_in(api, "acc-viewer-2", ("viewer",))
    assert (await api.client.post(f"/api/jobs/{job_id}/{action}")).status_code == 403
    assert (await api.client.patch(f"/api/jobs/{job_id}", json={"name": "hack"})).status_code == 403
    card = (await api.client.get(f"/api/jobs/{job_id}")).json()
    assert (card["status"], card["name"]) == ("running", "access")


async def test_a_viewer_can_read_everything_it_needs(api: Api) -> None:
    await sign_in(api, "acc-maker-2", ("operator",))
    job_id = (await api.client.post("/api/jobs", json=BODY)).json()["id"]
    await sign_in(api, "acc-viewer-3", ("viewer",))
    for path in (
        "/api/jobs",
        f"/api/jobs/{job_id}",
        f"/api/jobs/{job_id}/items",
        f"/api/jobs/{job_id}/events",
        "/api/workers",
        "/api/auth/me",
    ):
        assert (await api.client.get(path)).status_code == 200, path


async def test_an_operator_and_an_admin_can_create_and_nobody_anonymous_can(api: Api) -> None:
    await sign_in(api, "acc-op", ("operator",))
    assert (await api.client.post("/api/jobs", json=BODY | {"name": "by-op"})).status_code == 201
    await sign_in(api, "acc-adm", ("admin",))
    assert (await api.client.post("/api/jobs", json=BODY | {"name": "by-adm"})).status_code == 201
    anonymous(api)
    assert (await api.client.post("/api/jobs", json=BODY)).status_code == 401


async def test_a_viewer_with_a_valid_csrf_token_is_still_refused(api: Api) -> None:
    await sign_in(api, "acc-viewer-4", ("viewer",))
    assert api.client.headers["X-CSRF-Token"]  # CSRF в порядке: отказ именно по роли
    response = await api.client.post("/api/jobs", json=BODY)
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
