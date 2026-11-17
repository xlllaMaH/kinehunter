"""Список агентов и PATCH агента для фронта (6.12)."""

import pytest
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key

pytestmark = pytest.mark.integration


async def register(api: Api, name: str, threads: int = 4) -> tuple[int, dict[str, str]]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": fresh_key(), "name": name, "threads": threads},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], {"Authorization": f"Bearer {data['token']}"}


async def beat(api: Api, wid: int, headers: dict[str, str]) -> dict[str, object]:
    response = await api.client.post(
        f"/api/workers/{wid}/heartbeat", json={"idempotency_key": fresh_key()}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


async def listing(api: Api) -> dict[int, dict[str, object]]:
    response = await api.client.get("/api/workers")
    assert response.status_code == 200
    return {w["id"]: w for w in response.json()}


async def test_list_shows_status_threads_and_the_live_snapshot(api: Api) -> None:
    wid, headers = await register(api, "adm-a", threads=6)
    before = (await listing(api))[wid]
    assert (before["name"], before["threads"], before["status"]) == ("adm-a", 6, "online")
    assert before["live"] is None
    await beat(api, wid, headers)
    after = (await listing(api))[wid]
    assert after["status"] == "online"
    assert after["last_heartbeat"] is not None
    assert after["live"]["name"] == "adm-a"  # type: ignore[index]


async def test_the_list_never_contains_tokens(api: Api) -> None:
    wid, headers = await register(api, "adm-secret")
    await beat(api, wid, headers)
    text = (await api.client.get("/api/workers")).text
    assert headers["Authorization"].split(" ", 1)[1] not in text
    assert "token" not in text


async def test_patch_threads_reaches_the_agent_through_the_heartbeat(api: Api) -> None:
    wid, headers = await register(api, "adm-threads", threads=4)
    response = await api.client.patch(f"/api/workers/{wid}", json={"threads": 9})
    assert response.status_code == 200
    assert response.json()["threads"] == 9
    assert (await beat(api, wid, headers))["threads"] == 9


async def test_disable_and_enable(api: Api) -> None:
    wid, headers = await register(api, "adm-off")
    await beat(api, wid, headers)
    off = await api.client.patch(f"/api/workers/{wid}", json={"enabled": False})
    assert off.json()["status"] == "disabled"
    assert "pause" in (await beat(api, wid, headers))["commands"]  # type: ignore[operator]
    assert (await listing(api))[wid]["status"] == "disabled"  # heartbeat не снимает отключение
    again = await api.client.patch(f"/api/workers/{wid}", json={"enabled": False})
    assert again.json()["status"] == "disabled"  # повтор безвреден
    on = await api.client.patch(f"/api/workers/{wid}", json={"enabled": True})
    assert on.json()["status"] == "offline"
    await beat(api, wid, headers)
    assert (await listing(api))[wid]["status"] == "online"


async def test_a_disabled_agent_gets_no_blocks(api: Api) -> None:
    wid, headers = await register(api, "adm-noblock")
    job = await api.client.post(
        "/api/jobs", json={"name": "j", "range_end": 99, "chunk_size": 50, "autostart": True}
    )
    assert job.status_code == 201
    await api.client.patch(f"/api/workers/{wid}", json={"enabled": False})
    lease = await api.client.post(
        f"/api/workers/{wid}/lease", json={"idempotency_key": fresh_key()}, headers=headers
    )
    assert lease.json()["chunk"] is None


@pytest.mark.parametrize("body", [{"threads": 0}, {"threads": 5000}, {"nope": 1}, {"enabled": "x"}])
async def test_patch_refuses_bad_input(api: Api, body: dict[str, object]) -> None:
    wid, _ = await register(api, "adm-bad")
    assert (await api.client.patch(f"/api/workers/{wid}", json=body)).status_code == 422


async def test_unknown_worker_is_404(api: Api) -> None:
    assert (await api.client.patch("/api/workers/987654", json={"threads": 2})).status_code == 404
