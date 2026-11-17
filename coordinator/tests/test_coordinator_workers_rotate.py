"""Ротация токена агента (6.14)."""

import pytest
from coordinator_stack import ENROLLMENT_KEY, Api, fresh_key
from sqlalchemy import text

pytestmark = pytest.mark.integration


async def register(api: Api, name: str) -> tuple[int, str]:
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": fresh_key(), "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], data["token"]


async def beat(api: Api, wid: int, token: str):  # type: ignore[no-untyped-def]
    return await api.client.post(
        f"/api/workers/{wid}/heartbeat",
        json={"idempotency_key": fresh_key()},
        headers={"Authorization": f"Bearer {token}"},
    )


async def test_the_new_token_arrives_in_the_heartbeat_and_the_old_one_still_works(api: Api) -> None:
    wid, old = await register(api, "rot-a")
    rotated = await api.client.post(f"/api/workers/{wid}/rotate-token")
    assert rotated.status_code == 200
    assert rotated.json()["rotated"] is True
    assert old not in rotated.text and "token" not in rotated.text.replace("rotated", "")

    first = await beat(api, wid, old)  # прежний токен ещё действует
    assert first.status_code == 200
    new = first.json()["new_token"]
    assert new and new != old
    again = await beat(api, wid, old)  # агент мог не получить ответ: токен отдаётся повторно
    assert again.json()["new_token"] == new

    switched = await beat(api, wid, new)
    assert switched.status_code == 200
    assert switched.json()["new_token"] is None
    # после перехода прежний токен больше не годится, не дожидаясь срока
    assert (await beat(api, wid, old)).status_code == 401
    assert (await beat(api, wid, new)).json()["new_token"] is None


async def test_the_old_token_expires_after_the_grace_period(api: Api) -> None:
    wid, old = await register(api, "rot-expire")
    await api.client.post(f"/api/workers/{wid}/rotate-token")
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE workers SET prev_token_expires_at = now() - interval '1 second' "
                "WHERE id = :w"
            ),
            {"w": wid},
        )
    assert (await beat(api, wid, old)).status_code == 401


async def test_without_redis_handover_the_agent_must_register_again(api: Api) -> None:
    wid, old = await register(api, "rot-lost")
    await api.client.post(f"/api/workers/{wid}/rotate-token")
    await api.app.state.redis.flushdb()  # потеряли ожидающий токен
    assert (await beat(api, wid, old)).json()["new_token"] is None
    # перерегистрация по ключу выдаёт рабочий токен и снимает ротацию
    again, fresh = await register(api, "rot-lost")
    assert again == wid
    assert (await beat(api, wid, fresh)).status_code == 200
    assert (await beat(api, wid, old)).status_code == 401


async def test_another_agents_token_does_not_help(api: Api) -> None:
    a, a_old = await register(api, "rot-x")
    b, b_token = await register(api, "rot-y")
    await api.client.post(f"/api/workers/{a}/rotate-token")
    assert (await beat(api, a, b_token)).status_code in (401, 403)
    assert (await beat(api, b, a_old)).status_code in (401, 403)


async def test_rotating_an_unknown_agent_is_404(api: Api) -> None:
    assert (await api.client.post("/api/workers/987654/rotate-token")).status_code == 404


async def test_the_rotation_is_visible_in_the_journal_without_the_token(api: Api) -> None:
    wid, _ = await register(api, "rot-log")
    await api.client.post(f"/api/workers/{wid}/rotate-token")
    async with api.app.state.session_factory() as session:
        row = (
            await session.execute(
                text("SELECT operation, message, details FROM events WHERE worker_id = :w"),
                {"w": wid},
            )
        ).all()
    assert [r.operation for r in row] == ["worker.token_rotated"]
    assert str(row[0].details) in ("None", "{}")
