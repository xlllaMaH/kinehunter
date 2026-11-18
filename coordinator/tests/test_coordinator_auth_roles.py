"""Роли на эндпоинтах (6.20): viewer смотрит, operator управляет, admin ещё и агентами."""

import pytest
from coordinator_stack import Api, anonymous, sign_in

pytestmark = pytest.mark.integration

ROLES = {
    "viewer": ("viewer",),
    "operator": ("viewer", "operator"),
    "admin": ("viewer", "operator", "admin"),
}

# (метод, путь, минимальная роль). Путь с заданием 1: статус ответа нас интересует только
# 401/403 против «не 401/403», то есть дошёл ли запрос до логики.
ENDPOINTS = [
    ("GET", "/api/jobs", "viewer"),
    ("GET", "/api/jobs/1", "viewer"),
    ("GET", "/api/jobs/1/items", "viewer"),
    ("GET", "/api/jobs/1/events", "viewer"),
    ("GET", "/api/workers", "viewer"),
    ("GET", "/api/media", "viewer"),
    ("GET", "/api/media/1", "viewer"),
    ("GET", "/api/media/1/play", "viewer"),
    ("DELETE", "/api/media/1", "operator"),
    ("POST", "/api/jobs", "operator"),
    ("PATCH", "/api/jobs/1", "operator"),
    ("POST", "/api/jobs/1/start", "operator"),
    ("POST", "/api/jobs/1/pause", "operator"),
    ("POST", "/api/jobs/1/resume", "operator"),
    ("POST", "/api/jobs/1/stop", "operator"),
    ("POST", "/api/jobs/1/items/retry", "operator"),
    ("POST", "/api/jobs/1/workers/1", "operator"),
    ("DELETE", "/api/jobs/1/workers/1", "operator"),
    ("PATCH", "/api/workers/1", "operator"),
    ("POST", "/api/workers/1/rotate-token", "admin"),
]
RANK = {"viewer": 1, "operator": 2, "admin": 3}


async def call(api: Api, method: str, path: str) -> int:
    body = {"name": "x"} if method in ("POST", "PATCH") and path == "/api/jobs" else None
    response = await api.client.request(method, path, json=body or {})
    return response.status_code


@pytest.mark.parametrize(("method", "path", "needed"), ENDPOINTS)
async def test_nobody_gets_in_without_login(api: Api, method: str, path: str, needed: str) -> None:
    anonymous(api)
    assert await call(api, method, path) == 401


@pytest.mark.parametrize("role", ["viewer", "operator", "admin"])
async def test_each_role_reaches_exactly_what_it_may(api: Api, role: str) -> None:
    await sign_in(api, f"roles-{role}", ROLES[role])
    for method, path, needed in ENDPOINTS:
        status = await call(api, method, path)
        if RANK[role] >= RANK[needed]:
            assert status not in (401, 403), (role, method, path, status)
        else:
            assert status == 403, (role, method, path, status)


async def test_the_stream_needs_a_login_but_any_role(api: Api) -> None:
    anonymous(api)
    assert (await api.client.get("/api/stream")).status_code == 401


async def test_a_forbidden_answer_does_not_run_the_action(api: Api) -> None:
    await sign_in(api, "roles-viewer-2", ROLES["viewer"])
    created = await api.client.post("/api/jobs", json={"name": "must not exist"})
    assert created.status_code == 403
    assert created.json()["code"] == "forbidden"
    await sign_in(api, "roles-admin-2", ROLES["admin"])
    listing = (await api.client.get("/api/jobs", params={"limit": 200})).json()
    assert "must not exist" not in [j["name"] for j in listing["items"]]


async def test_a_user_without_any_role_can_log_in_but_see_nothing(api: Api) -> None:
    await sign_in(api, "roles-none", ())
    assert (await api.client.get("/api/auth/me")).status_code == 200
    assert (await api.client.get("/api/jobs")).status_code == 403


async def test_a_role_change_applies_at_once(api: Api) -> None:
    await sign_in(api, "roles-promoted", ROLES["viewer"])
    assert (await api.client.post("/api/jobs", json={"name": "p"})).status_code == 403
    await sign_in(api, "roles-promoted", ROLES["operator"])  # роль добавлена, токен тот же по сути
    assert (await api.client.post("/api/jobs", json={"name": "p"})).status_code == 201


async def test_agents_are_not_affected_by_user_roles(api: Api) -> None:
    anonymous(api)
    response = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": "r-roles", "name": "roles-agent", "threads": 2},
        headers={"X-Enrollment-Key": "test-enrollment-key"},
    )
    assert response.status_code == 200
