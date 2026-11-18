"""API серверов (9.14): доступ, шифрование, отпечаток, проверка, деплой и права."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from coordinator.credentials import CredentialsBox
from coordinator.services import servers as service
from coordinator.ssh import deploy
from coordinator_stack import ENROLLMENT_KEY, Api, sign_in
from cryptography.fernet import Fernet
from fake_sshd import FakeSshd, healthy
from pydantic import SecretStr
from sqlalchemy import text

pytestmark = pytest.mark.integration

SSH_PASSWORD = "ssh-pass-very-secret-42"
KEY = Fernet.generate_key().decode()
TMP = "/tmp/vd-deploy.TestDir1"
_counter = iter(range(1, 10_000))


def unique(prefix: str = "srv") -> str:
    return f"{prefix}-{next(_counter)}"


def good_handler(command: str) -> tuple[str, str, int]:
    if "mktemp -d" in command:
        return (f"{TMP}\n", "", 0)
    if "systemd-detect-virt" in command:
        return ("", "", 1)
    if "systemctl is-active" in command:
        return ("active\n", "", 0)
    return healthy(command)


@pytest.fixture
async def sshd() -> AsyncIterator[FakeSshd]:
    server = await FakeSshd(password=SSH_PASSWORD, handler=good_handler).start()
    yield server
    await server.stop()


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deploy, "SERVICE_START_WAIT_S", 0)
    monkeypatch.setattr(service, "VERIFY_POLL_S", 0.05)


@pytest.fixture
def enabled(api: Api, tmp_path: Path) -> Api:
    """Включает страницу серверов: ключ шифрования, артефакт агента и сертификат."""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "vd_agent-1.4.2-py3-none-any.whl").write_bytes(b"agent")
    (dist / "vd_shared-1.4.2-py3-none-any.whl").write_bytes(b"shared")
    (dist / "requirements.txt").write_bytes(b"httpx==0.28.1 \\\n    --hash=sha256:abc\n")
    ca = tmp_path / "ca.crt"
    ca.write_bytes(b"-----BEGIN CERTIFICATE-----\nCA\n")
    settings = api.app.state.settings
    settings.credentials_key = SecretStr(KEY)
    settings.agent_dist_dir = dist
    settings.agent_ca_file = ca
    settings.deploy_register_timeout_s = 5.0
    api.app.state.__dict__.pop("agent_latest_version", None)
    return api


def body(sshd: FakeSshd, **over: Any) -> dict[str, Any]:
    return {
        "name": unique(),
        "host": "127.0.0.1",
        "port": sshd.port,
        "ssh_user": "deploy",
        "auth_type": "password",
        "password": SSH_PASSWORD,
        "threads": 8,
    } | over


async def create(api: Api, sshd: FakeSshd, **over: Any) -> dict[str, Any]:
    response = await api.client.post("/api/servers", json=body(sshd, **over))
    assert response.status_code == 201, response.text
    return dict(response.json())


async def confirmed(api: Api, sshd: FakeSshd, **over: Any) -> dict[str, Any]:
    """Сервер с подтверждённым отпечатком (две проверки и подтверждение)."""
    server = await create(api, sshd, **over)
    checked = (await api.client.post(f"/api/servers/{server['id']}/check")).json()
    trust = await api.client.post(
        f"/api/servers/{server['id']}/trust-host-key",
        json={"fingerprint": checked["pending_fingerprint"]},
    )
    assert trust.status_code == 200, trust.text
    return dict(trust.json())


async def register_worker_soon(api: Api, name: str, version: str = "1.4.2") -> None:
    """Имитирует агента: через мгновение он регистрируется и шлёт heartbeat."""
    await asyncio.sleep(0.3)
    async with api.app.state.session_factory() as session, session.begin():
        await session.execute(
            text(
                "INSERT INTO workers (name, threads, status, version, last_heartbeat) "
                "VALUES (:n, 8, 'online', :v, now()) "
                "ON CONFLICT (name) DO UPDATE SET last_heartbeat = now(), version = :v"
            ),
            {"n": name, "v": version},
        )


async def wait_status(api: Api, server_id: int, *wanted: str) -> dict[str, Any]:
    for _ in range(200):
        data = (await api.client.get(f"/api/servers/{server_id}")).json()
        if data["status"] in wanted:
            return dict(data)
        await asyncio.sleep(0.05)
    raise AssertionError(f"server stayed {data['status']}: {data['deploy_log']}")  # type: ignore[possibly-undefined]


# --- создание и секреты ---


async def test_create_returns_no_secret_and_stores_it_encrypted(
    enabled: Api, sshd: FakeSshd
) -> None:
    server = await create(enabled, sshd)
    assert SSH_PASSWORD not in str(server)
    assert server["status"] == "new" and server["host_key_confirmed"] is False
    assert not {"password", "private_key", "secret_enc"} & set(server)
    async with enabled.app.state.session_factory() as session:
        stored = (
            await session.execute(
                text("SELECT secret_enc FROM servers WHERE id = :i"), {"i": server["id"]}
            )
        ).scalar_one()
    assert SSH_PASSWORD not in stored
    assert CredentialsBox(KEY).decrypt(stored) == {"password": SSH_PASSWORD}


async def test_without_a_credentials_key_the_servers_page_is_off(api: Api, sshd: FakeSshd) -> None:
    response = await api.client.post("/api/servers", json=body(sshd))
    assert response.status_code == 503
    assert response.json()["code"] == "credentials_disabled"


async def test_only_an_admin_can_touch_servers(enabled: Api, sshd: FakeSshd) -> None:
    server = await create(enabled, sshd)
    for role in ("viewer", "operator"):
        await sign_in(enabled, f"srv-{role}", (role,))
        assert (await enabled.client.get("/api/servers")).status_code == 403
        assert (await enabled.client.get(f"/api/servers/{server['id']}")).status_code == 403
        assert (await enabled.client.post("/api/servers", json=body(sshd))).status_code == 403
        assert (await enabled.client.post(f"/api/servers/{server['id']}/check")).status_code == 403
        assert (await enabled.client.post(f"/api/servers/{server['id']}/deploy")).status_code == 403
        assert (await enabled.client.delete(f"/api/servers/{server['id']}")).status_code == 403


@pytest.mark.parametrize(
    "over",
    [
        {"name": "bad name"},
        {"host": "bad host"},
        {"host": "host;rm -rf /"},
        {"ssh_user": "root; id"},
        {"port": 70000},
        {"password": None},
        {"threads": 0},
        {"agent_settings": {"COORDINATOR_URL": "http://evil"}},
        {"agent_settings": {"DOWNLOAD_MAX_HEIGHT": 5}},
        {"auth_type": "key", "password": None},
    ],
)
async def test_invalid_servers_are_refused(
    enabled: Api, sshd: FakeSshd, over: dict[str, Any]
) -> None:
    response = await enabled.client.post("/api/servers", json=body(sshd, **over))
    assert response.status_code == 422, response.text
    assert SSH_PASSWORD not in response.text  # ошибка не повторяет присланный пароль


async def test_an_unreadable_private_key_is_refused_at_creation(
    enabled: Api, sshd: FakeSshd
) -> None:
    response = await enabled.client.post(
        "/api/servers",
        json=body(sshd, auth_type="key", password=None, private_key="not a key at all"),
    )
    assert response.status_code == 422
    assert response.json()["code"] == "bad_key"
    assert "not a key at all" not in response.text


async def test_duplicate_and_online_agent_names_are_refused(enabled: Api, sshd: FakeSshd) -> None:
    server = await create(enabled, sshd)
    again = await enabled.client.post("/api/servers", json=body(sshd, name=server["name"]))
    assert (again.status_code, again.json()["code"]) == (409, "name_taken")
    await register_worker_soon(enabled, "already-online")
    taken = await enabled.client.post("/api/servers", json=body(sshd, name="already-online"))
    assert (taken.status_code, taken.json()["code"]) == (409, "agent_name_in_use")


# --- проверка и отпечаток ---


async def test_first_check_shows_the_fingerprint_and_does_not_log_in(
    enabled: Api, sshd: FakeSshd
) -> None:
    server = await create(enabled, sshd)
    checked = (await enabled.client.post(f"/api/servers/{server['id']}/check")).json()
    assert checked["pending_fingerprint"] == sshd.fingerprint
    assert checked["host_key_confirmed"] is False and checked["status"] == "new"
    assert sshd.commands == []  # без подтверждённого ключа на сервер не входим


async def test_confirming_a_wrong_fingerprint_is_refused(enabled: Api, sshd: FakeSshd) -> None:
    server = await create(enabled, sshd)
    nothing = await enabled.client.post(
        f"/api/servers/{server['id']}/trust-host-key", json={"fingerprint": "SHA256:whatever1234"}
    )
    assert (nothing.status_code, nothing.json()["code"]) == (409, "nothing_to_confirm")
    await enabled.client.post(f"/api/servers/{server['id']}/check")
    wrong = await enabled.client.post(
        f"/api/servers/{server['id']}/trust-host-key", json={"fingerprint": "SHA256:whatever1234"}
    )
    assert (wrong.status_code, wrong.json()["code"]) == (409, "fingerprint_changed")


async def test_check_after_confirmation_reads_the_server(enabled: Api, sshd: FakeSshd) -> None:
    server = await confirmed(enabled, sshd)
    assert server["host_key_confirmed"] and server["host_key_fingerprint"] == sshd.fingerprint
    checked = (await enabled.client.post(f"/api/servers/{server['id']}/check")).json()
    assert checked["status"] == "checked" and checked["last_error"] is None
    assert checked["check_info"]["python"] == "Python 3.12.4"
    assert checked["check_info"]["problems"] == []


async def test_a_server_that_does_not_meet_the_requirements_is_failed(
    enabled: Api, sshd: FakeSshd
) -> None:
    server = await confirmed(enabled, sshd)
    sshd.handler = lambda c: ("offline\n", "", 0) if "is-system-running" in c else good_handler(c)
    checked = (await enabled.client.post(f"/api/servers/{server['id']}/check")).json()
    assert checked["status"] == "failed" and "systemd" in checked["last_error"]


async def test_a_changed_host_key_blocks_and_shows_the_new_one(
    enabled: Api, sshd: FakeSshd
) -> None:
    server = await confirmed(enabled, sshd)
    old = sshd.fingerprint
    import asyncssh

    sshd.host_key = asyncssh.generate_private_key("ssh-ed25519")
    await sshd.stop()
    await sshd.start()
    async with enabled.app.state.session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE servers SET port = :p WHERE id = :i"), {"p": sshd.port, "i": server["id"]}
        )
    checked = (await enabled.client.post(f"/api/servers/{server['id']}/check")).json()
    assert checked["status"] == "failed" and "changed" in checked["last_error"]
    assert checked["pending_fingerprint"] == sshd.fingerprint != old
    assert checked["host_key_fingerprint"] == old  # прежний пин не заменён без подтверждения
    assert sshd.commands == []


async def test_a_wrong_password_is_reported_without_leaking_it(
    enabled: Api, sshd: FakeSshd
) -> None:
    server = await confirmed(enabled, sshd, password="a-wrong-password-1")
    checked = (await enabled.client.post(f"/api/servers/{server['id']}/check")).json()
    assert checked["status"] == "failed" and "rejected" in checked["last_error"]
    assert "a-wrong-password-1" not in str(checked)


# --- изменение и удаление ---


async def test_changing_the_address_resets_the_confirmed_key(enabled: Api, sshd: FakeSshd) -> None:
    server = await confirmed(enabled, sshd)
    same = (await enabled.client.patch(f"/api/servers/{server['id']}", json={"threads": 4})).json()
    assert same["threads"] == 4 and same["host_key_confirmed"] is True
    moved = (
        await enabled.client.patch(f"/api/servers/{server['id']}", json={"host": "localhost"})
    ).json()
    assert moved["host_key_confirmed"] is False and moved["status"] == "new"


async def test_patch_validates_settings_and_replaces_access(enabled: Api, sshd: FakeSshd) -> None:
    server = await create(enabled, sshd)
    bad = await enabled.client.patch(
        f"/api/servers/{server['id']}", json={"agent_settings": {"X": "1"}}
    )
    assert bad.status_code == 422
    ok = await enabled.client.patch(
        f"/api/servers/{server['id']}",
        json={"access": {"auth_type": "password", "password": "brand-new-password-9"}},
    )
    assert ok.status_code == 200 and "brand-new-password-9" not in ok.text


async def test_delete_forgets_the_server(enabled: Api, sshd: FakeSshd) -> None:
    server = await create(enabled, sshd)
    assert (await enabled.client.delete(f"/api/servers/{server['id']}")).status_code == 204
    assert (await enabled.client.get(f"/api/servers/{server['id']}")).status_code == 404


# --- деплой ---


async def test_deploy_needs_a_confirmed_host_key(enabled: Api, sshd: FakeSshd) -> None:
    server = await create(enabled, sshd)
    response = await enabled.client.post(f"/api/servers/{server['id']}/deploy")
    assert (response.status_code, response.json()["code"]) == (409, "host_key_unconfirmed")
    assert sshd.commands == []


async def test_successful_deploy_ends_deployed_with_the_agent_linked(
    enabled: Api, sshd: FakeSshd
) -> None:
    server = await confirmed(enabled, sshd)
    asyncio.create_task(register_worker_soon(enabled, server["name"]))
    response = await enabled.client.post(f"/api/servers/{server['id']}/deploy")
    assert response.status_code == 202 and response.json()["status"] == "deploying"
    done = await wait_status(enabled, server["id"], "deployed", "failed")
    assert done["status"] == "deployed", done["last_error"]
    assert done["agent_version"] == "1.4.2" and done["latest_version"] == "1.4.2"
    assert done["worker_id"] is not None and done["deployed_at"] is not None
    assert done["deploy_log"][0] == "checking the server"
    assert done["deploy_log"][-1] == "agent 1.4.2 is running"
    everything = "\n".join(sshd.commands + done["deploy_log"])
    assert ENROLLMENT_KEY not in everything and SSH_PASSWORD not in everything
    env = sshd.uploads[f"{TMP}/agent.env"].decode()
    assert f"WORKER_NAME={server['name']}\n" in env and "THREADS=8\n" in env


async def test_a_second_deploy_while_one_runs_is_refused(enabled: Api, sshd: FakeSshd) -> None:
    server = await confirmed(enabled, sshd)
    gate = asyncio.Event()
    original = sshd.handler

    def slow(command: str) -> tuple[str, str, int]:
        return original(command)  # type: ignore[misc]

    sshd.handler = slow
    asyncio.create_task(register_worker_soon(enabled, server["name"]))
    first = await enabled.client.post(f"/api/servers/{server['id']}/deploy")
    assert first.status_code == 202
    second = await enabled.client.post(f"/api/servers/{server['id']}/deploy")
    assert (second.status_code, second.json()["code"]) == (409, "deploy_in_progress")
    assert (await enabled.client.delete(f"/api/servers/{server['id']}")).status_code == 409
    gate.set()
    await wait_status(enabled, server["id"], "deployed", "failed")


async def test_a_failed_deploy_is_recorded_with_the_reason(enabled: Api, sshd: FakeSshd) -> None:
    server = await confirmed(enabled, sshd)
    sshd.handler = lambda c: (
        ("", "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES", 1)
        if "--require-hashes" in c
        else good_handler(c)
    )
    await enabled.client.post(f"/api/servers/{server['id']}/deploy")
    done = await wait_status(enabled, server["id"], "deployed", "failed")
    assert done["status"] == "failed"
    assert "dependencies" in done["last_error"] and "DO NOT MATCH" in done["last_error"]
    assert done["deploy_log"][-1].startswith("failed: ")
    # после ошибки можно исправить и повторить
    sshd.handler = good_handler
    asyncio.create_task(register_worker_soon(enabled, server["name"]))
    await enabled.client.post(f"/api/servers/{server['id']}/deploy")
    assert (await wait_status(enabled, server["id"], "deployed", "failed"))["status"] == "deployed"


async def test_no_registration_in_time_fails_the_deploy(enabled: Api, sshd: FakeSshd) -> None:
    enabled.app.state.settings.deploy_register_timeout_s = 0.3
    server = await confirmed(enabled, sshd)
    await enabled.client.post(f"/api/servers/{server['id']}/deploy")
    done = await wait_status(enabled, server["id"], "deployed", "failed")
    assert done["status"] == "failed" and "did not register" in done["last_error"]


async def test_missing_artifact_or_enrollment_key_is_a_clear_error(
    enabled: Api, sshd: FakeSshd
) -> None:
    server = await confirmed(enabled, sshd)
    enabled.app.state.settings.agent_dist_dir = Path("/no/such/dir")
    response = await enabled.client.post(f"/api/servers/{server['id']}/deploy")
    assert (response.status_code, response.json()["code"]) == (503, "artifact_missing")


async def test_a_restart_marks_interrupted_deploys_as_failed(enabled: Api, sshd: FakeSshd) -> None:
    server = await create(enabled, sshd)
    async with enabled.app.state.session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE servers SET status = 'deploying' WHERE id = :i"), {"i": server["id"]}
        )
    assert await service.fail_interrupted_deploys(enabled.app.state.session_factory) >= 1
    after = (await enabled.client.get(f"/api/servers/{server['id']}")).json()
    assert after["status"] == "failed" and "interrupted" in after["last_error"]


async def test_server_actions_are_audited_without_secrets(enabled: Api, sshd: FakeSshd) -> None:
    server = await create(enabled, sshd)
    await enabled.client.post(f"/api/servers/{server['id']}/check")
    async with enabled.app.state.session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT action, target_type, target_id, details::text FROM audit_log "
                    "WHERE target_type = 'server' AND target_id = :i ORDER BY id"
                ),
                {"i": str(server["id"])},
            )
        ).all()
    assert [r[0] for r in rows] == ["server.check"]
    assert SSH_PASSWORD not in str(rows)
