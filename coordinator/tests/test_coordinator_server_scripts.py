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
