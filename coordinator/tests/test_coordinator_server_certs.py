"""Сертификат сервера (12.01): имена и IP из CERT_HOSTS попадают в SAN."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from coordinator_stack import ROOT

SCRIPT = ROOT / "deploy" / "make-certs.sh"
GIT_BASH = r"C:\Program Files\Git\bin\bash.exe"


def _find_bash() -> str | None:
    """bash с openssl (на Windows первым в PATH бывает bash от WSL без дистрибутива)."""
    for candidate in (shutil.which("bash"), GIT_BASH):
        if not candidate or not Path(candidate).exists():
            continue
        probe = subprocess.run(  # noqa: S603
            [candidate, "-c", "command -v openssl"], capture_output=True, check=False
        )
        if probe.returncode == 0:
            return candidate
    return None


BASH = _find_bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="нужны bash и openssl")


def _run(tmp_path: Path, hosts: str | None) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "CERT_DIR": str(tmp_path)}
    if hosts is not None:
        env["CERT_HOSTS"] = hosts
    return subprocess.run(  # noqa: S603
        [str(BASH), str(SCRIPT)], env=env, capture_output=True, text=True, check=False
    )


def _san(tmp_path: Path) -> str:
    script = 'openssl x509 -in "$1" -noout -ext subjectAltName'
    out = subprocess.run(  # noqa: S603
        [str(BASH), "-c", script, "_", str(tmp_path / "server.crt")],
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout


def test_default_certificate_keeps_the_stand_names(tmp_path: Path) -> None:
    result = _run(tmp_path, None)
    assert result.returncode == 0, result.stderr
    san = _san(tmp_path)
    for name in ("DNS:proxy", "DNS:coordinator", "DNS:localhost", "IP Address:127.0.0.1"):
        assert name in san
    assert "frolteam" not in san


def test_server_names_and_ips_are_added_to_the_san(tmp_path: Path) -> None:
    result = _run(tmp_path, "frolteam.ru, 203.0.113.5")
    assert result.returncode == 0, result.stderr
    san = _san(tmp_path)
    assert "DNS:frolteam.ru" in san
    assert "IP Address:203.0.113.5" in san
    assert "DNS:proxy" in san


def test_a_bad_name_is_refused_and_nothing_is_written(tmp_path: Path) -> None:
    result = _run(tmp_path, "evil.ru,IP:1.1.1.1")
    assert result.returncode == 2
    assert not (tmp_path / "server.crt").exists()
