import pytest
from coordinator.api.deps import CurrentWorker
from coordinator.db.session import create_engine
from coordinator_stack import ENROLLMENT_KEY, Api
from sqlalchemy import text

pytestmark = pytest.mark.integration

REGISTER = "/api/workers/register"
FORGED_SECRET = "x" * 43


async def register(api: Api, name: str) -> tuple[int, str]:
    response = await api.client.post(
        REGISTER,
        json={"idempotency_key": "a", "name": name, "threads": 4},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    data = response.json()
    return data["worker_id"], data["token"]


async def run_sql(api: Api, sql: str, **params: object) -> object:
    engine = create_engine(api.stack.database_url)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return result.scalar() if result.returns_rows else None
    finally:
        await engine.dispose()


@pytest.fixture
async def whoami(api: Api) -> Api:
    """К настоящему приложению добавлен пробный маршрут, закрытый проверкой токена."""

    async def handler(worker: CurrentWorker) -> dict[str, object]:
        return {"id": worker.id, "name": worker.name}

    api.app.add_api_route("/api/workers/{worker_id}/whoami", handler, methods=["GET"])
    return api


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_a_valid_token_opens_the_route(whoami: Api) -> None:
    worker_id, token = await register(whoami, "auth-ok")
    response = await whoami.client.get(f"/api/workers/{worker_id}/whoami", headers=bearer(token))
    assert response.status_code == 200
    assert response.json() == {"id": worker_id, "name": "auth-ok"}


async def test_the_scheme_is_case_insensitive(whoami: Api) -> None:
    worker_id, token = await register(whoami, "auth-case")
    response = await whoami.client.get(
        f"/api/workers/{worker_id}/whoami", headers={"Authorization": f"bearer {token}"}
    )
    assert response.status_code == 200


async def test_no_header_is_401_with_a_challenge(whoami: Api) -> None:
    worker_id, _ = await register(whoami, "auth-none")
    response = await whoami.client.get(f"/api/workers/{worker_id}/whoami")
    assert response.status_code == 401
    assert response.json()["code"] == "missing_token"
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "header",
    [
        "",
        "Bearer",
        "Bearer ",
        "Basic dXNlcjpwYXNz",
        "Token abc",
        "abc",
        "Bearer no-dot-token",
        "Bearer x.y",
        "Bearer -5.abc",
        "Bearer 1e3.abc",
    ],
)
async def test_a_malformed_authorization_is_401(whoami: Api, header: str) -> None:
    worker_id, _ = await register(whoami, "auth-bad")
    response = await whoami.client.get(
        f"/api/workers/{worker_id}/whoami", headers={"Authorization": header}
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_the_right_id_with_a_wrong_secret_is_401(whoami: Api) -> None:
    worker_id, token = await register(whoami, "auth-secret")
    forged = f"{worker_id}.{FORGED_SECRET}"
    response = await whoami.client.get(f"/api/workers/{worker_id}/whoami", headers=bearer(forged))
    assert response.status_code == 401
    assert token not in response.text


async def test_an_unknown_worker_looks_the_same_as_a_wrong_secret(whoami: Api) -> None:
    worker_id, _ = await register(whoami, "auth-same")
    wrong = await whoami.client.get(
        f"/api/workers/{worker_id}/whoami", headers=bearer(f"{worker_id}.{FORGED_SECRET}")
    )
    unknown = await whoami.client.get(
        "/api/workers/987654321/whoami", headers=bearer(f"987654321.{FORGED_SECRET}")
    )
    assert (wrong.status_code, wrong.json()) == (unknown.status_code, unknown.json())


async def test_a_worker_without_a_token_cannot_authenticate(whoami: Api) -> None:
    worker_id = await run_sql(
        whoami, "INSERT INTO workers (name, threads) VALUES ('auth-seeded', 4) RETURNING id"
    )
    response = await whoami.client.get(
        f"/api/workers/{worker_id}/whoami", headers=bearer(f"{worker_id}.{FORGED_SECRET}")
    )
    assert response.status_code == 401


async def test_the_old_token_stops_working_after_re_registration(whoami: Api) -> None:
    worker_id, old = await register(whoami, "auth-rotate")
    _, new = await register(whoami, "auth-rotate")
    path = f"/api/workers/{worker_id}/whoami"
    assert (await whoami.client.get(path, headers=bearer(old))).status_code == 401
    assert (await whoami.client.get(path, headers=bearer(new))).status_code == 200


async def test_a_valid_token_of_another_worker_is_403(whoami: Api) -> None:
    first_id, first_token = await register(whoami, "auth-first")
    second_id, _ = await register(whoami, "auth-second")
    response = await whoami.client.get(
        f"/api/workers/{second_id}/whoami", headers=bearer(first_token)
    )
    assert response.status_code == 403
    assert response.json()["code"] == "wrong_worker"
    assert first_id != second_id


async def test_a_disabled_worker_can_still_authenticate(whoami: Api) -> None:
    worker_id, token = await register(whoami, "auth-disabled")
    await run_sql(whoami, "UPDATE workers SET status = 'disabled' WHERE id = :i", i=worker_id)
    response = await whoami.client.get(f"/api/workers/{worker_id}/whoami", headers=bearer(token))
    assert response.status_code == 200


async def test_a_non_numeric_path_id_is_a_validation_error(whoami: Api) -> None:
    _, token = await register(whoami, "auth-path")
    response = await whoami.client.get("/api/workers/abc/whoami", headers=bearer(token))
    assert response.status_code == 422
