"""Скрипты сервера (12.04): init-env.sh создаёт .env, preflight.sh проверяет его и сертификат."""

import os
import re
import subprocess
from pathlib import Path

import pytest
from coordinator_stack import ROOT
from shell_tools import find_bash

BASH = find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="нужны bash и openssl")

INIT = ROOT / "deploy" / "server" / "init-env.sh"
PREFLIGHT = ROOT / "deploy" / "server" / "preflight.sh"
CERTS = ROOT / "deploy" / "make-certs.sh"


def _bash(script: Path, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    full_env = {"PATH": os.environ["PATH"], **env}
    return subprocess.run(  # noqa: S603
        [str(BASH), str(script), *args], env=full_env, capture_output=True, text=True, check=False
    )


def _read(path: Path) -> dict[str, str]:
    pairs = (
        line.split("=", 1)
        for line in path.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.startswith("#")
    )
    return {key: value for key, value in pairs}


def test_init_env_writes_every_secret_and_prints_none_of_them(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    result = _bash(INIT, "frolteam.ru", env={"ENV_FILE": str(env_file)})
    assert result.returncode == 0, result.stderr
    values = _read(env_file)
    assert values["SERVER_URL"] == "https://frolteam.ru"
    assert values["CERT_HOSTS"] == "frolteam.ru"
    assert values["HTTPS_PORT"] == "443"
    for name in ("POSTGRES_PASSWORD", "JWT_SECRET", "ADMIN_PASSWORD", "AGENT_ENROLLMENT_KEY"):
        assert len(values[name]) >= 32, name
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}=", values["CREDENTIALS_KEY"])  # ключ Fernet
    assert re.fullmatch(r"GK[0-9a-f]{24}", values["S3_AGENT_KEY_ID"])
    assert re.fullmatch(r"[0-9a-f]{64}", values["S3_READ_SECRET"])
    assert values["S3_AGENT_SECRET"] != values["S3_READ_SECRET"]
    for secret in ("POSTGRES_PASSWORD", "ADMIN_PASSWORD", "JWT_SECRET"):
        assert values[secret] not in result.stdout + result.stderr


def test_init_env_never_overwrites_an_existing_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("KEEP=me\n", encoding="utf-8")
    result = _bash(INIT, "frolteam.ru", env={"ENV_FILE": str(env_file)})
    assert result.returncode == 0
    assert "nothing changed" in result.stdout
    assert env_file.read_text(encoding="utf-8") == "KEEP=me\n"


def test_init_env_refuses_a_missing_or_odd_address(tmp_path: Path) -> None:
    for args in ((), ("bad host",), ("evil.ru/x",)):
        result = _bash(INIT, *args, env={"ENV_FILE": str(tmp_path / ".env")})
        assert result.returncode == 2
    assert not (tmp_path / ".env").exists()


def _prepared(tmp_path: Path, cert_hosts: str) -> dict[str, str]:
    env_file = tmp_path / ".env"
    assert _bash(INIT, "frolteam.ru", env={"ENV_FILE": str(env_file)}).returncode == 0
    certs = tmp_path / "certs"
    made = _bash(CERTS, env={"CERT_DIR": str(certs), "CERT_HOSTS": cert_hosts})
    assert made.returncode == 0, made.stderr
    return {"ENV_FILE": str(env_file), "CERT_FILE": str(certs / "server.crt")}


def test_preflight_passes_when_the_certificate_has_the_server_name(tmp_path: Path) -> None:
    result = _bash(PREFLIGHT, env=_prepared(tmp_path, "frolteam.ru"))
    assert result.returncode == 0, result.stderr
    assert "ok (frolteam.ru)" in result.stdout


def test_preflight_stops_when_the_certificate_is_for_another_name(tmp_path: Path) -> None:
    result = _bash(PREFLIGHT, env=_prepared(tmp_path, "other.example"))
    assert result.returncode == 1
    assert "frolteam.ru" in result.stderr


def test_preflight_stops_on_a_placeholder_or_missing_secret(tmp_path: Path) -> None:
    env = _prepared(tmp_path, "frolteam.ru")
    env_file = Path(env["ENV_FILE"])
    text = env_file.read_text(encoding="utf-8")
    env_file.write_text(re.sub(r"(?m)^ADMIN_PASSWORD=.*$", "ADMIN_PASSWORD=change-me", text))
    assert "ADMIN_PASSWORD" in _bash(PREFLIGHT, env=env).stderr
    env_file.write_text(re.sub(r"(?m)^CREDENTIALS_KEY=.*$", "CREDENTIALS_KEY=", text))
    assert "CREDENTIALS_KEY" in _bash(PREFLIGHT, env=env).stderr


def test_preflight_without_env_file_points_to_init_env(tmp_path: Path) -> None:
    result = _bash(PREFLIGHT, env={"ENV_FILE": str(tmp_path / "none"), "CERT_FILE": "x"})
    assert result.returncode == 1
    assert "init-env.sh" in result.stderr


@pytest.mark.parametrize(
    "name",
    ["init-env.sh", "preflight.sh", "prepare-host.sh", "prepare-worker.sh", "create-user.sh"],
)
def test_every_server_script_is_valid_bash(name: str) -> None:
    script = ROOT / "deploy" / "server" / name
    result = subprocess.run(  # noqa: S603
        [str(BASH), "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_prepare_host_dry_run_opens_only_ssh_and_https(tmp_path: Path) -> None:
    release = tmp_path / "os-release"
    release.write_text("ID=ubuntu\nVERSION_CODENAME=noble\n", encoding="utf-8")
    env = {
        "DRY_RUN": "1",
        "FORCE_DOCKER_INSTALL": "1",
        "SSH_PORT": "2222",
        "SUDO_USER": "deploy",
        "OS_RELEASE": str(release),
        "PATH": "/usr/bin:/bin",
    }
    result = _bash(ROOT / "deploy" / "server" / "prepare-host.sh", env=env)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    # на чистой системе (в PATH нет docker) шаги установки идут до файрвола
    assert "docker-compose-plugin" in out and "download.docker.com/linux/ubuntu" in out
    assert out.index("docker-compose-plugin") < out.index("ufw limit")
    assert "+ ufw limit 2222/tcp" in out and "+ ufw allow 443/tcp" in out
    assert "+ ufw default deny incoming" in out
    assert "+ usermod -aG docker deploy" in out  # пользователь sudo попадает в группу docker
    # ssh разрешается раньше включения файрвола: иначе можно отрезать себя от сервера
    assert out.index("ufw limit 2222/tcp") < out.index("ufw --force enable")
    assert out.count("ufw allow") == 1 and out.count("ufw limit") == 1


def test_prepare_scripts_refuse_to_run_without_root() -> None:
    if os.geteuid() == 0 if hasattr(os, "geteuid") else False:
        pytest.skip("тест запущен от root")
    for name in ("prepare-host.sh", "prepare-worker.sh"):
        result = _bash(ROOT / "deploy" / "server" / name, env={})
        assert result.returncode == 1
        assert "root" in result.stderr


CREATE_USER = ROOT / "deploy" / "server" / "create-user.sh"


def test_create_user_dry_run_sets_sudo_without_password_and_docker_group() -> None:
    result = _bash(CREATE_USER, "deploy", "--docker", env={"DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "+ adduser --disabled-password --gecos  deploy" in out
    assert "+ passwd deploy" in out
    assert "/etc/sudoers.d/90-deploy: deploy ALL=(ALL) NOPASSWD:ALL" in out
    assert "+ usermod -aG docker deploy" in out
    # без --docker группа docker не выдаётся
    plain = _bash(CREATE_USER, "deploy", env={"DRY_RUN": "1"}).stdout
    assert "usermod" not in plain


@pytest.mark.parametrize("args", [(), ("root",), ("Bad Name",), ("x",), ("deploy", "--wat")])
def test_create_user_refuses_bad_arguments(args: tuple[str, ...]) -> None:
    result = _bash(CREATE_USER, *args, env={"DRY_RUN": "1"})
    assert result.returncode == 2
    assert "usage" in result.stderr


def test_create_user_refuses_to_run_without_root() -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("тест запущен от root")
    result = _bash(CREATE_USER, "deploy", env={})
    assert result.returncode == 1
    assert "root" in result.stderr


def test_init_env_sets_real_site_defaults_for_agents(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    assert _bash(INIT, "frolteam.ru", env={"ENV_FILE": str(env_file)}).returncode == 0
    values = _read(env_file)
    assert values["AGENT_TARGET_BASE_URL"] == "https://kinescope.io"
    assert values["AGENT_ALLOWED_TARGET_HOSTS"] == "kinescope.io,*.kinescopecdn.net"
    assert values["AGENT_DOWNLOAD_MAX_HEIGHT"] == "144"
    assert values["AGENT_STORAGE_LIMIT_MB"] == "18000"
    assert values["AGENT_MIN_FREE_SPACE_MB"] == "4000"


def test_preflight_demands_the_agent_site_defaults(tmp_path: Path) -> None:
    env = _prepared(tmp_path, "frolteam.ru")
    env_file = Path(env["ENV_FILE"])
    text = env_file.read_text(encoding="utf-8")
    env_file.write_text(re.sub(r"(?m)^AGENT_TARGET_BASE_URL=.*$", "", text), encoding="utf-8")
    result = _bash(PREFLIGHT, env=env)
    assert result.returncode == 1
    assert "AGENT_TARGET_BASE_URL" in result.stderr


PREPARE_WORKER = ROOT / "deploy" / "server" / "prepare-worker.sh"


def test_prepare_worker_opens_the_metrics_port_only_for_the_master_ip() -> None:
    result = _bash(PREPARE_WORKER, env={"DRY_RUN": "1", "MASTER_IP": "203.0.113.7"})
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "+ ufw allow from 203.0.113.7 to any port 9101 proto tcp" in out
    assert out.index("port 9101") < out.index("ufw --force enable")  # правило до включения
    assert "9101" in out.split("ufw default deny incoming")[0]


def test_prepare_worker_keeps_the_metrics_port_closed_without_master_ip() -> None:
    result = _bash(PREPARE_WORKER, env={"DRY_RUN": "1"})
    assert result.returncode == 0, result.stderr
    assert "9101" not in result.stdout


@pytest.mark.parametrize("bad", ["frolteam.ru", "1.2.3", "1.2.3.4; rm", "0.0.0.0/0"])
def test_prepare_worker_refuses_a_master_ip_that_is_not_an_ipv4_address(bad: str) -> None:
    result = _bash(PREPARE_WORKER, env={"DRY_RUN": "1", "MASTER_IP": bad})
    assert result.returncode == 2
    assert "MASTER_IP" in result.stderr
