import pytest
from coordinator.security import hash_token, worker_id_from_token
from coordinator_stack import ENROLLMENT_KEY, Api
from sqlalchemy import text

pytestmark = pytest.mark.integration

URL = "/api/workers/register"
KEY = {"X-Enrollment-Key": ENROLLMENT_KEY}


def body(name: str, **over: object) -> dict[str, object]:
    return {"idempotency_key": "reg-1", "name": name, "threads": 8} | over


async def stored(api: Api, name: str) -> dict[str, object]:
    from coordinator.db.session import create_engine

    engine = create_engine(api.stack.database_url)
    try:
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT id, name, threads, version, status, token_hash, last_heartbeat "
                        "FROM workers WHERE name = :n"
                    ),
                    {"n": name},
                )
            ).one()
        return dict(row._mapping)
    finally:
        await engine.dispose()


async def test_a_new_agent_is_registered_and_gets_a_token(api: Api) -> None:
    response = await api.client.post(URL, json=body("reg-new", version="1.2"), headers=KEY)
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"worker_id", "token", "heartbeat_interval_s"}
    assert data["heartbeat_interval_s"] == 5.0
    assert worker_id_from_token(data["token"]) == data["worker_id"]

    row = await stored(api, "reg-new")
    assert (row["id"], row["threads"], row["version"], row["status"]) == (
        data["worker_id"],
        8,
        "1.2",
        "online",
    )
    assert row["last_heartbeat"] is not None


async def test_only_the_hash_of_the_token_is_stored(api: Api) -> None:
    data = (await api.client.post(URL, json=body("reg-hash"), headers=KEY)).json()
    row = await stored(api, "reg-hash")
    assert row["token_hash"] == hash_token(data["token"])
    assert data["token"] not in str(row)


async def test_registering_again_keeps_the_agent_and_replaces_the_token(api: Api) -> None:
    first = (await api.client.post(URL, json=body("reg-twice"), headers=KEY)).json()
    second = (await api.client.post(URL, json=body("reg-twice"), headers=KEY)).json()
    assert second["worker_id"] == first["worker_id"]
    assert second["token"] != first["token"]
    row = await stored(api, "reg-twice")
    assert row["token_hash"] == hash_token(second["token"])  # прежний токен больше не подходит


async def test_a_seeded_agent_keeps_its_thread_count(api: Api) -> None:
    from coordinator.db.session import create_engine

    engine = create_engine(api.stack.database_url)
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO workers (name, threads) VALUES ('reg-seeded', 32)"))
    await engine.dispose()
    data = (await api.client.post(URL, json=body("reg-seeded", threads=999), headers=KEY)).json()
    assert data["worker_id"] is not None
    assert (await stored(api, "reg-seeded"))["threads"] == 32


@pytest.mark.parametrize("headers", [{}, {"X-Enrollment-Key": "wrong"}, {"X-Enrollment-Key": ""}])
async def test_a_wrong_or_missing_enrollment_key_is_refused(
    api: Api, headers: dict[str, str]
) -> None:
    response = await api.client.post(URL, json=body("reg-denied"), headers=headers)
    assert response.status_code == 401
    assert response.json()["code"] == "bad_enrollment_key"
    assert ENROLLMENT_KEY not in response.text


async def test_a_refused_registration_creates_nothing(api: Api) -> None:
    await api.client.post(URL, json=body("reg-ghost"), headers={"X-Enrollment-Key": "wrong"})
    with pytest.raises(Exception):  # noqa: B017  # строки нет, .one() бросает NoResultFound
        await stored(api, "reg-ghost")


async def test_registration_is_off_when_no_key_is_configured(api: Api) -> None:
    api.app.state.settings = api.app.state.settings.model_copy(
        update={"agent_enrollment_key": None}
    )
    response = await api.client.post(URL, json=body("reg-off"), headers=KEY)
    assert response.status_code == 503
    assert response.json()["code"] == "enrollment_disabled"


@pytest.mark.parametrize(
    "override",
    [{"threads": 0}, {"threads": 5000}, {"name": ""}, {"idempotency_key": ""}, {"extra": 1}],
)
async def test_an_invalid_body_is_rejected(api: Api, override: dict[str, object]) -> None:
    response = await api.client.post(URL, json=body("reg-bad") | override, headers=KEY)
    assert response.status_code == 422


async def test_the_name_is_cleaned_of_control_characters(api: Api) -> None:
    data = (await api.client.post(URL, json=body("reg-\x00clean"), headers=KEY)).json()
    assert data["worker_id"] is not None
    assert (await stored(api, "reg-clean"))["id"] == data["worker_id"]


async def test_the_error_format_is_the_shared_one(api: Api) -> None:
    response = await api.client.post(URL, json=body("x"), headers={})
    assert set(response.json()) == {"code", "detail"}
