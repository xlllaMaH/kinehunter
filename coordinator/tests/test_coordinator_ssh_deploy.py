"""Деплой агента по SSH (9.03, 9.04, 9.05): шаги, секреты, юнит, откат (против поддельного sshd)."""

from collections.abc import AsyncIterator, Callable

import pytest
from coordinator.domain.enums import ServerAuthType
from coordinator.ssh import deploy, unit
from coordinator.ssh.artifact import AgentArtifact
from coordinator.ssh.client import SshTarget
from coordinator.ssh.deploy import DeployError, DeploySpec, Verification
from fake_sshd import FakeSshd, healthy

ENROLLMENT_KEY = "enroll-key-0123456789abcdef"
PASSWORD = "ssh-password-xyz-98765"
TMP = "/tmp/vd-deploy.AbCd1234"

ARTIFACT = AgentArtifact(
    version="1.4.2",
    wheels={
        "vd_agent-1.4.2-py3-none-any.whl": b"agent-wheel",
        "vd_shared-1.4.2-py3-none-any.whl": b"shared-wheel",
    },
    requirements=b"httpx==0.28.1 \\\n    --hash=sha256:abc\n",
    digest="abc123abc123",
)


def make_spec(**settings: str) -> DeploySpec:
    env = unit.AgentEnv(
        name="srv-1",
        threads=16,
        coordinator_url="https://proxy:8443",
        enrollment_key=ENROLLMENT_KEY,
        settings=settings,
    )
    return DeploySpec(env=env, ca_pem=b"-----BEGIN CERTIFICATE-----\nCA\n", artifact=ARTIFACT)


def handler(overrides: Callable[[str], tuple[str, str, int] | None] | None = None):  # type: ignore[no-untyped-def]
    def respond(command: str) -> tuple[str, str, int]:
        if overrides is not None and (answer := overrides(command)) is not None:
            return answer
        if "mktemp -d" in command:
            return (f"{TMP}\n", "", 0)
        if "systemd-detect-virt" in command:
            return ("", "", 1)  # не контейнер
        if "systemctl is-active" in command:
            return ("active\n", "", 0)
        return healthy(command)

    return respond


@pytest.fixture(autouse=True)
def no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deploy, "SERVICE_START_WAIT_S", 0)


@pytest.fixture
async def sshd() -> AsyncIterator[FakeSshd]:
    server = await FakeSshd(password=PASSWORD, handler=handler()).start()
    yield server
    await server.stop()


def target(sshd: FakeSshd, user: str = "deploy") -> SshTarget:
    return SshTarget("127.0.0.1", sshd.port, user, ServerAuthType.PASSWORD, {"password": PASSWORD})


async def registered(version: str | None = "1.4.2", ok: bool = True) -> Verification:
    return Verification(registered=ok, version=version, detail="" if ok else "no heartbeat in 60 s")


async def run_deploy(
    sshd: FakeSshd,
    *,
    spec: DeploySpec | None = None,
    verify: Callable[[], object] = registered,  # type: ignore[assignment]
    user: str = "deploy",
) -> tuple[deploy.DeployResult, list[str]]:
    lines: list[str] = []

    async def progress(line: str) -> None:
        lines.append(line)

    sshd.user = user
    result = await deploy.deploy_agent(
        target(sshd, user),
        sshd.host_key_text,
        spec or make_spec(),
        progress,
        verify,  # type: ignore[arg-type]
    )
    return result, lines


async def test_successful_deploy_runs_the_steps_in_order(sshd: FakeSshd) -> None:
    result, lines = await run_deploy(sshd)
    assert result.version == "1.4.2"
    commands = sshd.commands
    order = [
        next(i for i, c in enumerate(commands) if needle in c)
        for needle in (
            "mktemp -d",
            "useradd",
            "-m venv",
            "--require-hashes",
            "--no-deps",
            "systemctl stop",
            "install -m 0600 -o root -g root",
            "systemctl daemon-reload",
            "systemctl restart",
            "systemctl is-active",
        )
    ]
    assert order == sorted(order)
    assert any("rm -rf " + TMP in c for c in commands)  # временная папка убрана
    assert lines[0] == "checking the server" and lines[-1] == "agent 1.4.2 is running"


async def test_chained_root_commands_are_wrapped_in_one_shell(sshd: FakeSshd) -> None:
    """`sudo a && b` даёт root только a: цепочки идут через `sudo sh -c '...'` целиком."""
    await run_deploy(sshd)
    for command in sshd.commands:
        if " && " in command and "sudo" in command:
            assert command.startswith("sudo -n sh -c "), command
    directories = next(c for c in sshd.commands if "install -d" in c)
    assert directories.startswith("sudo -n sh -c ") and "/etc/vd-agent" in directories


async def test_files_land_in_the_temp_dir_and_settings_are_complete(sshd: FakeSshd) -> None:
    await run_deploy(
        sshd, spec=make_spec(DOWNLOAD_MAX_HEIGHT="144", TARGET_BASE_URL="http://mock:8101")
    )
    assert set(sshd.uploads) >= {
        f"{TMP}/vd_agent-1.4.2-py3-none-any.whl",
        f"{TMP}/vd_shared-1.4.2-py3-none-any.whl",
        f"{TMP}/requirements.txt",
        f"{TMP}/ca.crt",
        f"{TMP}/agent.env",
        f"{TMP}/unit",
    }
    env = sshd.uploads[f"{TMP}/agent.env"].decode()
    assert "WORKER_NAME=srv-1\n" in env
    assert "COORDINATOR_URL=https://proxy:8443\n" in env
    assert f"COORDINATOR_CA_FILE={unit.CA_FILE}\n" in env
    assert "DOWNLOAD_MAX_HEIGHT=144\n" in env and "TARGET_BASE_URL=http://mock:8101\n" in env
    assert f"AGENT_ENROLLMENT_KEY={ENROLLMENT_KEY}\n" in env
    assert "chmod 0600" in next(c for c in sshd.commands if f"{TMP}/agent.env" in c)


async def test_secrets_never_appear_in_commands_or_progress(sshd: FakeSshd) -> None:
    result, lines = await run_deploy(sshd)
    everything = "\n".join(sshd.commands + lines + result.log)
    assert ENROLLMENT_KEY not in everything
    assert PASSWORD not in everything


async def test_unit_runs_as_the_agent_user_and_restarts_on_failure(sshd: FakeSshd) -> None:
    await run_deploy(sshd)
    text = sshd.uploads[f"{TMP}/unit"].decode()
    assert "User=vd-agent" in text and "Restart=on-failure" in text
    assert "User=root" not in text
    assert f"EnvironmentFile={unit.ENV_FILE}" in text
    assert "ProtectSystem=strict" in text  # на настоящем сервере изоляция включена
    install = next(c for c in sshd.commands if f"{unit.ENV_FILE}" in c and "install" in c)
    assert "-m 0600 -o root -g root" in install


async def test_in_a_container_the_unit_has_no_filesystem_sandbox(sshd: FakeSshd) -> None:
    sshd.handler = handler(lambda c: ("", "", 0) if "systemd-detect-virt" in c else None)
    await run_deploy(sshd)
    text = sshd.uploads[f"{TMP}/unit"].decode()
    assert "NoNewPrivileges=true" in text
    assert "ProtectSystem" not in text


async def test_root_user_runs_without_sudo(sshd: FakeSshd) -> None:
    await run_deploy(sshd, user="root")
    assert not any("sudo" in c for c in sshd.commands)


async def test_a_failed_check_stops_before_anything_is_uploaded(sshd: FakeSshd) -> None:
    sshd.handler = handler(lambda c: ("offline\n", "", 0) if "is-system-running" in c else None)
    with pytest.raises(DeployError) as error:
        await run_deploy(sshd)
    assert error.value.step == "check" and "systemd" in error.value.message
    assert not any("mktemp" in c for c in sshd.commands)
    assert sshd.uploads == {}


async def test_pip_failure_names_the_step_and_cleans_up(sshd: FakeSshd) -> None:
    sshd.handler = handler(
        lambda c: (
            ("", "ERROR: Hashes are required\nTHESE PACKAGES DO NOT MATCH", 1)
            if "--require-hashes" in c
            else None
        )
    )
    with pytest.raises(DeployError) as error:
        await run_deploy(sshd)
    assert error.value.step == "dependencies"
    assert "DO NOT MATCH" in error.value.message
    assert any("rm -rf " + TMP in c for c in sshd.commands)
    assert not any("systemctl restart" in c for c in sshd.commands)  # старый агент не тронут


async def test_inactive_service_is_rolled_back(sshd: FakeSshd) -> None:
    sshd.handler = handler(lambda c: ("failed\n", "", 3) if "systemctl is-active" in c else None)
    with pytest.raises(DeployError) as error:
        await run_deploy(sshd)
    assert error.value.step == "start" and "failed" in error.value.message
    assert any("venv.old" in c and "systemctl start" in c for c in sshd.commands)


async def test_no_registration_is_rolled_back(sshd: FakeSshd) -> None:
    async def never() -> Verification:
        return Verification(registered=False, detail="no heartbeat in 60 s")

    with pytest.raises(DeployError) as error:
        await run_deploy(sshd, verify=never)
    assert error.value.step == "register" and "no heartbeat" in error.value.message
    assert any("venv.old" in c and "systemctl start" in c for c in sshd.commands)


async def test_wrong_reported_version_is_a_failure(sshd: FakeSshd) -> None:
    async def old_version() -> Verification:
        return Verification(registered=True, version="0.9.0")

    with pytest.raises(DeployError) as error:
        await run_deploy(sshd, verify=old_version)
    assert error.value.step == "version" and "0.9.0" in error.value.message


# --- настройки и юнит сами по себе ---


def test_settings_allowlist_and_ranges() -> None:
    assert unit.validate_agent_settings({"DOWNLOAD_MAX_HEIGHT": 144, "STORAGE_LIMIT_MB": "0"}) == {
        "DOWNLOAD_MAX_HEIGHT": "144",
        "STORAGE_LIMIT_MB": "0",
    }
    for bad in (
        {"COORDINATOR_URL": "http://evil"},  # чужой ключ
        {"DOWNLOAD_MAX_HEIGHT": "100"},  # вне диапазона
        {"DOWNLOAD_WORKERS": "many"},
        {"TARGET_BASE_URL": "ftp://x"},
        {"TARGET_BASE_URL": "http://ok\nAGENT_ENROLLMENT_KEY=stolen"},  # вторая строка в файле
        {"ALLOWED_TARGET_HOSTS": "a b"},
        {"ALLOWED_TARGET_HOSTS": "a;rm -rf /"},
    ):
        with pytest.raises(unit.SettingsError):
            unit.validate_agent_settings(bad)


def test_env_rejects_odd_names_urls_and_keys() -> None:
    base = {"name": "srv-1", "threads": 4, "coordinator_url": "https://h:8443"}
    unit.render_env(unit.AgentEnv(enrollment_key="abcdefgh1234", **base))  # type: ignore[arg-type]
    for over in (
        {"name": "bad name"},
        {"name": "x\nPATH=/evil"},
        {"coordinator_url": "https://h\nX=1"},
        {"enrollment_key": "short"},
        {"enrollment_key": "key with space 12345"},
    ):
        params = {"enrollment_key": "abcdefgh1234"} | base | over
        with pytest.raises(unit.SettingsError):
            unit.render_env(unit.AgentEnv(**params))  # type: ignore[arg-type]


# --- заливка в S3 у агентов на серверах (11.13) ---------------------------------------------

S3 = unit.S3Env(
    endpoint="https://proxy:8443/s3",
    bucket="videos",
    access_key="GKabcdef0123456789abcdef",
    secret_key="0123456789abcdef0123456789abcdef",
    sign_host="garage:3900",
)
BASE_ENV = {"name": "srv-1", "threads": 4, "coordinator_url": "https://h:8443"}


def test_env_without_s3_has_no_s3_lines() -> None:
    text = unit.render_env(unit.AgentEnv(enrollment_key="abcdefgh1234", **BASE_ENV))  # type: ignore[arg-type]
    assert "S3_" not in text


def test_env_with_s3_carries_endpoint_key_and_the_signed_host() -> None:
    text = unit.render_env(unit.AgentEnv(enrollment_key="abcdefgh1234", s3=S3, **BASE_ENV))  # type: ignore[arg-type]
    lines = dict(line.split("=", 1) for line in text.splitlines())
    assert lines["S3_ENDPOINT"] == "https://proxy:8443/s3"
    assert lines["S3_SIGN_HOST"] == "garage:3900"
    assert lines["S3_ACCESS_KEY_ID"] == S3.access_key
    assert lines["S3_SECRET"] == S3.secret_key
    assert lines["S3_BUCKET"] == "videos"
    assert lines["DELETE_LOCAL_AFTER_UPLOAD"] == "true"  # видео стирается с сервера после заливки


def test_s3_secret_is_not_in_the_repr() -> None:
    assert S3.secret_key not in repr(S3)


@pytest.mark.parametrize(
    "over",
    [
        {"endpoint": "https://h/s3\nX=1"},
        {"bucket": "a b"},
        {"access_key": "key\nS3_SECRET=x"},
        {"secret_key": "short"},
        {"secret_key": "has space in it 123456"},
        {"sign_host": "garage:3900\nX=1"},
    ],
)
def test_s3_values_with_odd_characters_are_refused(over: dict[str, str]) -> None:
    bad = unit.S3Env(
        **(
            {
                "endpoint": S3.endpoint,
                "bucket": S3.bucket,
                "access_key": S3.access_key,
                "secret_key": S3.secret_key,
                "sign_host": S3.sign_host,
            }
            | over
        )
    )
    with pytest.raises(unit.SettingsError):
        unit.render_env(unit.AgentEnv(enrollment_key="abcdefgh1234", s3=bad, **BASE_ENV))  # type: ignore[arg-type]


def test_the_server_copy_can_be_kept() -> None:
    kept = unit.S3Env(
        endpoint=S3.endpoint,
        bucket=S3.bucket,
        access_key=S3.access_key,
        secret_key=S3.secret_key,
        sign_host=S3.sign_host,
        delete_local=False,
    )
    text = unit.render_env(unit.AgentEnv(enrollment_key="abcdefgh1234", s3=kept, **BASE_ENV))  # type: ignore[arg-type]
    assert "DELETE_LOCAL_AFTER_UPLOAD=false" in text
