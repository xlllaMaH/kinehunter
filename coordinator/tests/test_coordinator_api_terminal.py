"""Терминал в браузере (9.06, 9.07): настоящий WebSocket, приложение и поддельный sshd."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
import uvicorn
import websockets
from coordinator_stack import Api, sign_in
from cryptography.fernet import Fernet
from fake_sshd import FakeSshd
from pydantic import SecretStr
from sqlalchemy import text
from websockets.exceptions import InvalidStatus

pytestmark = pytest.mark.integration

SSH_PASSWORD = "term-ssh-pass-777"
_names = iter(range(1, 1000))


@pytest.fixture
async def sshd() -> AsyncIterator[FakeSshd]:
    server = await FakeSshd(password=SSH_PASSWORD).start()
    yield server
    await server.stop()


@pytest.fixture
async def live(api: Api) -> AsyncIterator[tuple[Api, str]]:
    """Приложение на настоящем порту (WebSocket через httpx не проверить)."""
    api.app.state.settings.credentials_key = SecretStr(Fernet.generate_key().decode())
    config = uvicorn.Config(api.app, host="127.0.0.1", port=0, lifespan="off", log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    async with asyncio.timeout(10):
        while not server.started:  # noqa: ASYNC110 (у uvicorn нет события готовности)
            await asyncio.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield api, f"127.0.0.1:{port}"
    server.should_exit = True
    await task


async def make_server(api: Api, sshd: FakeSshd, *, confirm: bool = True) -> int:
    response = await api.client.post(
        "/api/servers",
        json={
            "name": f"term-{next(_names)}",
            "host": "127.0.0.1",
            "port": sshd.port,
            "ssh_user": "deploy",
            "auth_type": "password",
            "password": SSH_PASSWORD,
        },
    )
    assert response.status_code == 201, response.text
    server_id = int(response.json()["id"])
    if confirm:
        checked = (await api.client.post(f"/api/servers/{server_id}/check")).json()
        trust = await api.client.post(
            f"/api/servers/{server_id}/trust-host-key",
            json={"fingerprint": checked["pending_fingerprint"]},
        )
        assert trust.status_code == 200
    return server_id


def connect(
    api: Api, address: str, server_id: int, *, origin: str | None = "same", cookie: bool = True
) -> Any:
    headers: dict[str, str] = {}
    if cookie:
        headers["Cookie"] = f"access_token={api.client.cookies.get('access_token')}"
    return websockets.connect(
        f"ws://{address}/api/servers/{server_id}/terminal?cols=100&rows=30",
        origin=f"http://{address}" if origin == "same" else origin,  # type: ignore[arg-type]
        additional_headers=headers,
        proxy=None,  # системные прокси ломают соединение с localhost
    )


async def read_until(ws: Any, needle: bytes, seconds: float = 5) -> bytes:
    buffer = b""
    async with asyncio.timeout(seconds):
        while needle not in buffer:
            message = await ws.recv()
            if isinstance(message, bytes):
                buffer += message
    return buffer


async def audit(api: Api, server_id: int) -> list[tuple[str, str, str]]:
    async with api.app.state.session_factory() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT action, result, coalesce(details->>'line', details->>'reason', '') "
                    "FROM audit_log WHERE target_type = 'server' AND target_id = :i "
                    "AND action LIKE 'terminal.%' ORDER BY id"
                ),
                {"i": str(server_id)},
            )
        ).all()
    return [(r[0], r[1], r[2]) for r in rows]


async def test_the_terminal_echoes_input_and_is_journalled(
    live: tuple[Api, str], sshd: FakeSshd
) -> None:
    api, address = live
    server_id = await make_server(api, sshd)
    async with connect(api, address, server_id) as ws:
        await ws.send(json.dumps({"t": "i", "d": "echo hi\r"}))
        assert b"echo hi" in await read_until(ws, b"echo hi")
        await ws.send(json.dumps({"t": "r", "c": 120, "r": 40}))
        await ws.send(json.dumps({"t": "i", "d": "exit\r"}))
        # оболочка закрылась: приходит итог
        async with asyncio.timeout(5):
            while True:
                message = await ws.recv()
                if isinstance(message, str):
                    # настоящий sshd даёт EOF (process_exit), поддельный рвёт канал
                    assert json.loads(message)["reason"] in ("process_exit", "connection_lost")
                    break
    assert sshd.shell_opened
    rows = await audit(api, server_id)
    actions = [r[0] for r in rows]
    assert actions[0] == "terminal.open" and actions[-1] == "terminal.close"
    assert ("terminal.command", "success", "echo hi") in rows
    assert SSH_PASSWORD not in str(rows)


async def test_a_dangerous_command_never_reaches_the_server(
    live: tuple[Api, str], sshd: FakeSshd
) -> None:
    api, address = live
    server_id = await make_server(api, sshd)
    async with connect(api, address, server_id) as ws:
        await ws.send(json.dumps({"t": "i", "d": "rm -rf /\r"}))
        output = await read_until(ws, b"blocked by policy")
        assert b"recursive delete" in output or b"blocked by policy" in output
        await ws.send(json.dumps({"t": "i", "d": "exit\r"}))
        await read_until(ws, b"exit")
    sent = b"".join(sshd.shell_input)
    assert b"rm -rf /\x03" in sent and b"rm -rf /\r" not in sent
    rows = await audit(api, server_id)
    assert ("terminal.blocked", "denied", "rm -rf /") in rows


async def test_without_a_session_cookie_the_handshake_is_refused(
    live: tuple[Api, str], sshd: FakeSshd
) -> None:
    api, address = live
    server_id = await make_server(api, sshd)
    with pytest.raises(InvalidStatus) as error:
        async with connect(api, address, server_id, cookie=False):
            pass
    assert error.value.response.status_code == 403


async def test_a_foreign_origin_is_refused(live: tuple[Api, str], sshd: FakeSshd) -> None:
    api, address = live
    server_id = await make_server(api, sshd)
    for origin in ("http://evil.example", None):
        with pytest.raises(InvalidStatus) as error:
            async with connect(api, address, server_id, origin=origin):
                pass
        assert error.value.response.status_code == 403
    assert sshd.shell_opened is False


@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_only_an_admin_gets_a_terminal(
    live: tuple[Api, str], sshd: FakeSshd, role: str
) -> None:
    api, address = live
    server_id = await make_server(api, sshd)
    await sign_in(api, f"term-{role}", (role,))
    with pytest.raises(InvalidStatus) as error:
        async with connect(api, address, server_id):
            pass
    assert error.value.response.status_code == 403
    assert sshd.shell_opened is False


async def test_a_server_without_a_confirmed_host_key_is_refused(
    live: tuple[Api, str], sshd: FakeSshd
) -> None:
    api, address = live
    server_id = await make_server(api, sshd, confirm=False)
    async with connect(api, address, server_id) as ws:
        message = json.loads(await asyncio.wait_for(ws.recv(), 5))
    assert message == {"t": "x", "reason": "host_key_unconfirmed"}
    assert sshd.shell_opened is False


async def test_an_unknown_server_is_refused(live: tuple[Api, str]) -> None:
    api, address = live
    with pytest.raises(InvalidStatus) as error:
        async with connect(api, address, 999_999):
            pass
    assert error.value.response.status_code == 403


async def test_bad_login_is_reported_not_leaked(live: tuple[Api, str], sshd: FakeSshd) -> None:
    api, address = live
    server_id = await make_server(api, sshd)
    async with api.app.state.session_factory() as session, session.begin():
        box = __import__("coordinator.credentials", fromlist=["CredentialsBox"]).CredentialsBox(
            api.app.state.settings.credentials_key.get_secret_value()
        )
        await session.execute(
            text("UPDATE servers SET secret_enc = :s WHERE id = :i"),
            {"s": box.encrypt({"password": "wrong-password-0"}), "i": server_id},
        )
    async with connect(api, address, server_id) as ws:
        message = json.loads(await asyncio.wait_for(ws.recv(), 5))
    assert message == {"t": "x", "reason": "auth_failed"}
