"""Логи и ответы API не содержат токенов и паролей (6.26)."""

import io
import json
import logging
from collections.abc import Iterator

import httpx
import pytest
from coordinator.main import secret_values
from coordinator_stack import ENROLLMENT_KEY, JWT_SECRET, PASSWORD, Api, anonymous, make_user

from shared import logs

pytestmark = pytest.mark.integration


@pytest.fixture
def captured_logs(api: Api) -> Iterator[io.StringIO]:
    """Боевая настройка логов (JSON, маскирование) с выводом в строку, как её делает lifespan."""
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    logs.clear_secrets()
    logs.configure_logging(service="test", level="DEBUG")
    stream = io.StringIO()
    handler = root.handlers[0]
    assert isinstance(handler, logging.StreamHandler)
    handler.setStream(stream)
    logs.register_secrets(secret_values(api.app.state.settings))
    yield stream
    root.handlers[:] = saved
    root.setLevel(level)
    logs.clear_secrets()


class Session:
    """Всё, что видел клиент: тексты ответов и значения секретов, выданных по ходу."""

    def __init__(self) -> None:
        self.responses: list[tuple[str, str]] = []
        self.secrets: dict[str, str] = {}

    def keep(self, label: str, response: httpx.Response) -> httpx.Response:
        self.responses.append((label, response.text))
        return response


async def drive(api: Api) -> Session:
    """Проходит основные сценарии: агент, вход (удачный и нет), задания, агенты, ротация."""
    seen = Session()
    await make_user(api, "sec-admin", ("admin",))
    anonymous(api)

    reg = await api.client.post(
        "/api/workers/register",
        json={"idempotency_key": "s-1", "name": "sec-agent", "threads": 2},
        headers={"X-Enrollment-Key": ENROLLMENT_KEY},
    )
    agent_token = reg.json()["token"]
    worker_id = reg.json()["worker_id"]
    seen.secrets["agent token"] = agent_token
    agent_headers = {"Authorization": f"Bearer {agent_token}"}

    bad = await api.client.post(
        "/api/auth/login", json={"username": "sec-admin", "password": "wrong password 1"}
    )
    seen.keep("login wrong", bad)
    good = await api.client.post(
        "/api/auth/login", json={"username": "sec-admin", "password": PASSWORD}
    )
    seen.keep("login ok", good)
    csrf = good.json()["csrf_token"]
    seen.secrets["login JWT"] = api.client.cookies["access_token"]
    headers = {"X-CSRF-Token": csrf}

    seen.keep(
        "422 on login",
        await api.client.post("/api/auth/login", json={"username": 5, "password": PASSWORD}),
    )
    seen.keep("me", await api.client.get("/api/auth/me"))
    job = seen.keep(
        "create job",
        await api.client.post(
            "/api/jobs", headers=headers, json={"name": "s", "range_end": 99, "autostart": True}
        ),
    )
    job_id = job.json()["id"]
    for path in (
        "/api/jobs",
        f"/api/jobs/{job_id}",
        f"/api/jobs/{job_id}/items",
        f"/api/jobs/{job_id}/events",
        "/api/workers",
        "/api/audit",
    ):
        seen.keep(path, await api.client.get(path))
    seen.keep("422 on job", await api.client.post("/api/jobs", headers=headers, json={"name": ""}))
    seen.keep(
        "patch worker",
        await api.client.patch(f"/api/workers/{worker_id}", headers=headers, json={"threads": 3}),
    )
    seen.keep(
        "rotate", await api.client.post(f"/api/workers/{worker_id}/rotate-token", headers=headers)
    )
    # агент после ротации: ответ на heartbeat по замыслу несёт новый токен, остальные ответы нет
    beat = await api.client.post(
        f"/api/workers/{worker_id}/heartbeat",
        json={"idempotency_key": "s-2"},
        headers=agent_headers,
    )
    assert beat.json()["new_token"]
    seen.secrets["rotated agent token"] = beat.json()["new_token"]
    lease = await api.client.post(
        f"/api/workers/{worker_id}/lease",
        json={"idempotency_key": "s-3"},
        headers={"Authorization": f"Bearer {beat.json()['new_token']}"},
    )
    seen.keep("lease", lease)
    seen.keep(
        "agent 401",
        await api.client.post(
            f"/api/workers/{worker_id}/lease",
            json={"idempotency_key": "s-4"},
            headers={"Authorization": "Bearer nope"},
        ),
    )
    seen.keep(
        "agent 422",
        await api.client.post(
            f"/api/workers/{worker_id}/lease", json={"idempotency_key": ""}, headers=agent_headers
        ),
    )
    return seen


def forbidden_in_responses(api: Api, seen: Session) -> dict[str, str]:
    settings = api.app.state.settings
    return {
        "user password": PASSWORD,
        "wrong password": "wrong password 1",
        "jwt signing key": JWT_SECRET,
        "enrollment key": ENROLLMENT_KEY,
        "database password": settings.database_url.get_secret_value()
        .split("//")[1]
        .split(":")[1]
        .split("@")[0],
        "argon2 hash": "$argon2",
        "hash column": "password_hash",
        "token hash column": "token_hash",
        **seen.secrets,
    }


async def test_responses_never_contain_secrets(api: Api) -> None:
    seen = await drive(api)
    forbidden = forbidden_in_responses(api, seen)
    for label, text in seen.responses:
        for what, value in forbidden.items():
            assert value not in text, f"{what} leaked in the response of {label!r}"


async def test_a_validation_error_does_not_echo_the_submitted_password(api: Api) -> None:
    anonymous(api)
    response = await api.client.post(
        "/api/auth/login", json={"username": 5, "password": "SuperSecretPw-123"}
    )
    assert response.status_code == 422
    assert "SuperSecretPw-123" not in response.text
    assert response.json()["detail"][0]["loc"]  # а понятное описание ошибки осталось


async def test_logs_never_contain_secrets(api: Api, captured_logs: io.StringIO) -> None:
    seen = await drive(api)
    log = logging.getLogger("coordinator.test")
    settings = api.app.state.settings
    # ошибки, в которых секреты могли бы оказаться по неосторожности
    log.error("db url %s", settings.database_url.get_secret_value())
    log.error("settings %r", settings)
    log.warning("agent sent %s", seen.secrets["agent token"])
    log.warning("cookie %s", seen.secrets["login JWT"])
    log.error("auth header Bearer %s", seen.secrets["rotated agent token"])
    log.info("login body %s", {"username": "sec-admin", "password": PASSWORD})
    try:
        raise RuntimeError(f"signing failed with key {JWT_SECRET} and password={PASSWORD}")
    except RuntimeError:
        log.exception("boom")
    logs.get_logger("coordinator.test").warning(
        "request",
        headers={
            "authorization": f"Bearer {seen.secrets['agent token']}",
            "x-enrollment-key": ENROLLMENT_KEY,
        },
        password=PASSWORD,
    )

    output = captured_logs.getvalue()
    assert output.strip(), "в журнал ничего не попало, проверка бессмысленна"
    forbidden = forbidden_in_responses(api, seen)
    # пароль тестовой базы из четырёх букв встречается в любом тексте; боевые пароли длиннее
    forbidden.pop("database password")
    forbidden.pop("argon2 hash")  # слова без секретного значения нас в логах не интересуют
    forbidden.pop("hash column")
    forbidden.pop("token hash column")
    for what, value in forbidden.items():
        assert value not in output, f"{what} leaked into the logs"
    assert logs.MASK in output
    for line in output.strip().splitlines():
        json.loads(line)  # каждая строка это JSON


def test_settings_repr_hides_every_secret(api: Api) -> None:
    text = repr(api.app.state.settings) + str(api.app.state.settings)
    for value in (JWT_SECRET, ENROLLMENT_KEY):
        assert value not in text
