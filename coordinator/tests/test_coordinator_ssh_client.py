"""SSH-клиент координатора (9.12): пин отпечатка, вход, команды, файлы, проверка сервера."""

from collections.abc import AsyncIterator

import asyncssh
import pytest
from coordinator.domain.enums import ServerAuthType
from coordinator.ssh import client
from coordinator.ssh.client import HostKeyMismatchError, SshError, SshTarget
from fake_sshd import FakeSshd

PASSWORD = "hunter2-very-secret"


def password_target(sshd: FakeSshd, *, password: str = PASSWORD, user: str = "deploy") -> SshTarget:
    return SshTarget("127.0.0.1", sshd.port, user, ServerAuthType.PASSWORD, {"password": password})


@pytest.fixture
async def sshd() -> AsyncIterator[FakeSshd]:
    server = await FakeSshd(password=PASSWORD).start()
    yield server
    await server.stop()


async def test_fetch_host_key_returns_the_servers_key(sshd: FakeSshd) -> None:
    found = await client.fetch_host_key("127.0.0.1", sshd.port)
    assert found.fingerprint == sshd.fingerprint
    assert found.public_key == sshd.host_key_text


async def test_without_a_confirmed_key_the_connection_is_refused(sshd: FakeSshd) -> None:
    with pytest.raises(HostKeyMismatchError) as error:
        await client.connect(password_target(sshd), None)
    assert error.value.fingerprint == sshd.fingerprint
    assert sshd.commands == []


async def test_connects_with_the_confirmed_key_and_runs_a_command(sshd: FakeSshd) -> None:
    sshd.replies = [("echo hi", ("hi\n", "", 0))]
    async with await client.connect(password_target(sshd), sshd.host_key_text) as conn:
        result = await client.run(conn, "echo hi")
    assert (result.code, result.stdout) == (0, "hi\n")


async def test_a_changed_host_key_is_refused_and_reported(sshd: FakeSshd) -> None:
    other = asyncssh.generate_private_key("ssh-ed25519").export_public_key().decode().strip()
    with pytest.raises(HostKeyMismatchError) as error:
        await client.connect(password_target(sshd), other)
    assert error.value.fingerprint == sshd.fingerprint  # что предлагает сервер сейчас
    assert "changed" in error.value.message
    assert sshd.commands == []


async def test_wrong_password_is_reported_without_leaking_it(sshd: FakeSshd) -> None:
    with pytest.raises(SshError) as error:
        await client.connect(password_target(sshd, password="not-the-password"), sshd.host_key_text)
    assert error.value.code == "auth_failed"
    assert "not-the-password" not in error.value.message


async def test_wrong_user_is_refused(sshd: FakeSshd) -> None:
    with pytest.raises(SshError) as error:
        await client.connect(password_target(sshd, user="root"), sshd.host_key_text)
    assert error.value.code == "auth_failed"


async def test_key_login_with_and_without_passphrase() -> None:
    user_key = asyncssh.generate_private_key("ssh-ed25519")
    sshd = await FakeSshd(authorized_key=user_key).start()
    try:
        plain = user_key.export_private_key().decode()
        locked = user_key.export_private_key(passphrase="open sesame").decode()
        for secret in (
            {"private_key": plain},
            {"private_key": locked, "passphrase": "open sesame"},
        ):
            target = SshTarget("127.0.0.1", sshd.port, "deploy", ServerAuthType.KEY, secret)
            async with await client.connect(target, sshd.host_key_text) as conn:
                assert (await client.run(conn, "true")).ok

        wrong = SshTarget(
            "127.0.0.1",
            sshd.port,
            "deploy",
            ServerAuthType.KEY,
            {"private_key": locked, "passphrase": "wrong"},
        )
        with pytest.raises(SshError) as error:
            await client.connect(wrong, sshd.host_key_text)
        assert error.value.code == "bad_key"
        assert "open sesame" not in error.value.message

        stranger = asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode()
        refused = SshTarget(
            "127.0.0.1", sshd.port, "deploy", ServerAuthType.KEY, {"private_key": stranger}
        )
        with pytest.raises(SshError) as error:
            await client.connect(refused, sshd.host_key_text)
        assert error.value.code == "auth_failed"
    finally:
        await sshd.stop()


async def test_unreachable_port_gives_a_clear_error() -> None:
    target = SshTarget("127.0.0.1", 1, "deploy", ServerAuthType.PASSWORD, {"password": "x"})
    with pytest.raises(SshError) as error:
        await client.fetch_host_key(target.host, target.port)
    assert error.value.code == "unreachable"


async def test_put_file_sends_bytes_and_quotes_the_path(sshd: FakeSshd) -> None:
    async with await client.connect(password_target(sshd), sshd.host_key_text) as conn:
        await client.put_file(conn, b"\x00binary\xff", "/tmp/dir with space/file.whl", mode="0600")
    assert sshd.uploads["/tmp/dir with space/file.whl"] == b"\x00binary\xff"
    assert "chmod 0600 '/tmp/dir with space/file.whl'" in sshd.commands[0]


async def test_put_file_failure_is_an_error(sshd: FakeSshd) -> None:
    sshd.replies = [("cat >", ("", "Permission denied", 1))]
    async with await client.connect(password_target(sshd), sshd.host_key_text) as conn:
        with pytest.raises(SshError) as error:
            await client.put_file(conn, b"x", "/root/x")
    assert error.value.code == "upload_failed"


def healthy(command: str) -> tuple[str, str, int]:
    if "os-release" in command:
        return ("Debian GNU/Linux 12\nx86_64\n", "", 0)
    if command.startswith("python3 --version"):
        return ("Python 3.12.4\n", "", 0)
    if "import venv" in command:
        return ("", "", 0)
    if "systemctl is-system-running" in command:
        return ("running\n", "", 0)
    if "ffmpeg" in command:
        return ("ffmpeg version 7.1.1\n", "", 0)
    if command.startswith("df"):
        return ("/dev/sda1 100000000 1000000 90000000 2% /\n", "", 0)
    return ("", "", 0)


async def check(sshd: FakeSshd, user: str = "deploy") -> client.ServerCheck:
    sshd.user = user
    target = password_target(sshd, user=user)
    async with await client.connect(target, sshd.host_key_text) as conn:
        return await client.check_server(conn, target)


async def test_a_healthy_server_passes_the_check(sshd: FakeSshd) -> None:
    sshd.handler = healthy
    result = await check(sshd)
    assert result.ok and result.warnings == []
    assert result.info["python"] == "Python 3.12.4"
    assert result.info["os"] == "Debian GNU/Linux 12"
    assert result.info["disk_free_mb"] > 1000
    assert any(c.startswith("sudo -n true") for c in sshd.commands)


async def test_root_does_not_need_sudo(sshd: FakeSshd) -> None:
    sshd.handler = healthy
    result = await check(sshd, user="root")
    assert result.ok
    assert not any("sudo" in c for c in sshd.commands)


@pytest.mark.parametrize(
    ("override", "problem"),
    [
        (
            lambda c: ("", "not found", 127) if c.startswith("python3 --version") else None,
            "not installed",
        ),
        (
            lambda c: ("Python 3.9.2\n", "", 0) if c.startswith("python3 --version") else None,
            "too old",
        ),
        (lambda c: ("", "No module", 1) if "import venv" in c else None, "venv"),
        (
            lambda c: ("", "a password is required", 1) if c.startswith("sudo -n true") else None,
            "sudo",
        ),
        (lambda c: ("offline\n", "", 0) if "is-system-running" in c else None, "systemd"),
    ],
)
async def test_blocking_problems_are_reported(sshd: FakeSshd, override, problem: str) -> None:  # type: ignore[no-untyped-def]
    sshd.handler = lambda c: override(c) or healthy(c)
    result = await check(sshd)
    assert not result.ok
    assert any(problem in item for item in result.problems), result.problems


async def test_missing_ffmpeg_and_low_disk_are_only_warnings(sshd: FakeSshd) -> None:
    def handler(command: str) -> tuple[str, str, int]:
        if "ffmpeg" in command:
            return ("", "", 1)
        if command.startswith("df"):
            return ("/dev/sda1 1000 900 100000 90% /\n", "", 0)
        return healthy(command)

    sshd.handler = handler
    result = await check(sshd)
    assert result.ok
    assert any("ffmpeg" in w for w in result.warnings)
    assert any("MB free" in w for w in result.warnings)
