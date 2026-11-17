"""Агент по HTTPS: доверяем только сертификату координатора (6.23)."""

import asyncio
import os
import shutil
import ssl
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from agent.config import AgentSettings
from agent.main import coordinator_tls

ENV = {
    "WORKER_NAME": "worker-01",
    "COORDINATOR_URL": "https://proxy:8443",
    "THREADS": "4",
    "STORAGE_PATH": "/tmp/x",
    "AGENT_ENROLLMENT_KEY": "k" * 12,
}


def settings(monkeypatch: pytest.MonkeyPatch, **extra: str) -> AgentSettings:
    for name, value in (ENV | extra).items():
        monkeypatch.setenv(name, value)
    return AgentSettings()  # type: ignore[call-arg]


@pytest.fixture
def certificate(tmp_path: Path) -> tuple[Path, Path]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed")
    crt, key = tmp_path / "server.crt", tmp_path / "server.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", key.name, "-out", crt.name, "-days", "2",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        env={**os.environ, "MSYS_NO_PATHCONV": "1"},
    )  # fmt: skip
    return crt, key


@pytest.fixture
async def https_server(certificate: tuple[Path, Path]) -> AsyncIterator[int]:
    crt, key = certificate
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(crt, key)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context)
    yield server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()


def test_a_ca_file_gives_a_context_that_trusts_only_that_file(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path]
) -> None:
    config = settings(monkeypatch, COORDINATOR_CA_FILE=str(certificate[0]))
    context = coordinator_tls(config)
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert len(context.get_ca_certs()) == 1  # ни одного системного центра сертификации


def test_without_a_ca_file_the_system_trust_store_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    assert coordinator_tls(settings(monkeypatch)) is True


def test_plain_http_is_allowed_but_warned_about(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    config = settings(monkeypatch, COORDINATOR_URL="http://coordinator:8000")
    with caplog.at_level("WARNING", logger="agent"):
        assert coordinator_tls(config) is True
    assert "not HTTPS" in caplog.text


async def test_the_pinned_certificate_is_accepted_and_any_other_server_is_refused(
    monkeypatch: pytest.MonkeyPatch, certificate: tuple[Path, Path], https_server: int
) -> None:
    config = settings(monkeypatch, COORDINATOR_CA_FILE=str(certificate[0]))
    url = f"https://localhost:{https_server}/"
    async with httpx.AsyncClient(verify=coordinator_tls(config), trust_env=False) as pinned:
        assert (await pinned.get(url)).text == "ok"
    # без доверия к нашему сертификату (системные центры) соединение должно рваться
    async with httpx.AsyncClient(verify=True, trust_env=False) as untrusted:
        with pytest.raises(httpx.ConnectError):
            await untrusted.get(url)
