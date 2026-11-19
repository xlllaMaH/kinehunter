"""Список агентов и PATCH агента для фронта (6.12)."""

import pytest
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key, sign_in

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


# --- удаление агента ---


async def test_an_admin_deletes_a_disabled_agent_and_the_name_can_be_taken_again(api: Api) -> None:
    wid, _ = await register(api, "adm-del")
    await api.client.patch(f"/api/workers/{wid}", json={"enabled": False})
    response = await api.client.delete(f"/api/workers/{wid}")
    assert response.status_code == 204
    assert wid not in await listing(api)
    again, _ = await register(api, "adm-del")  # имя свободно: служба на сервере зарегистрируется
    assert again != wid


async def test_an_online_agent_cannot_be_deleted(api: Api) -> None:
    wid, headers = await register(api, "adm-del-online")
    await beat(api, wid, headers)
    response = await api.client.delete(f"/api/workers/{wid}")
    assert response.status_code == 409
    assert response.json()["code"] == "worker_online"
    assert wid in await listing(api)  # ничего не удалено


async def test_deleting_a_missing_agent_is_404(api: Api) -> None:
    response = await api.client.delete("/api/workers/987654")
    assert response.status_code == 404
    assert response.json()["code"] == "worker_not_found"


async def test_the_blocks_of_a_deleted_agent_go_back_to_the_queue(api: Api) -> None:
    from coordinator.db.session import create_engine
    from sqlalchemy import text

    wid, headers = await register(api, "adm-del-blocks")
    job = await api.client.post(
        "/api/jobs", json={"name": "del", "range_end": 49, "chunk_size": 50, "autostart": True}
    )
    job_id = job.json()["id"]
    lease = await api.client.post(
        f"/api/workers/{wid}/lease", json={"idempotency_key": fresh_key()}, headers=headers
    )
    assert lease.json()["chunk"] is not None
    await api.client.patch(f"/api/workers/{wid}", json={"enabled": False})
    assert (await api.client.delete(f"/api/workers/{wid}")).status_code == 204

    engine = create_engine(api.stack.database_url)
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text("SELECT status, leased_by FROM range_chunks WHERE job_id = :j"),
                    {"j": job_id},
                )
            ).all()
    finally:
        await engine.dispose()
    assert [tuple(r) for r in rows] == [("pending", None)]


async def test_only_an_admin_can_delete_an_agent(api: Api) -> None:
    wid, _ = await register(api, "adm-del-role")
    await api.client.patch(f"/api/workers/{wid}", json={"enabled": False})
    for role in ("viewer", "operator"):
        await sign_in(api, f"del-{role}", (role,))
        assert (await api.client.delete(f"/api/workers/{wid}")).status_code == 403
    await sign_in(api, "del-admin", ("admin",))
    assert (await api.client.delete(f"/api/workers/{wid}")).status_code == 204
