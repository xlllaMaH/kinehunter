"""Настоящий SSH-сервер на asyncssh внутри теста: проверяем клиент без Docker и без сети.

Сервер принимает пароль и/или ключ, отвечает на команды по заготовленным ответам и запоминает всё,
что ему прислали (команды и файлы, залитые через `cat > путь`).
"""

import re
from collections.abc import Callable
from typing import Any

import asyncssh
import pytest

Reply = tuple[str, str, int]  # stdout, stderr, код возврата


_LOOPBACK_SSH_WORKS: bool | None = None  # результат самопроверки, одна на процесс


async def _skip_if_loopback_ssh_is_broken() -> None:
    """Пропускает тест, если на этой машине вход по SSH внутри процесса не проходит.

    На одном из CI-раннеров аутентификация к локальному asyncssh-серверу зависала до тайм-аута
    (в чистом контейнере python:3.12 те же тесты проходят). Тогда тесты клиента SSH не говорят
    ничего о коде, и их лучше пропустить явно, чем получить красный пайплайн. Проверка делается
    один раз: поднимает минимальный сервер и входит на него с паролем за 3 секунды.
    """
    global _LOOPBACK_SSH_WORKS
    if _LOOPBACK_SSH_WORKS is None:
        server = await asyncssh.create_server(
            lambda: _ProbeAuth(),
            "127.0.0.1",
            0,
            server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
            process_factory=lambda process: process.exit(0),
            encoding=None,
        )
        try:
            port = server.sockets[0].getsockname()[1]
            async with asyncssh.connect(
                "127.0.0.1",
                port,
                username="probe",
                password="probe",
                known_hosts=None,
                config=None,
                agent_path=None,
                client_keys=None,
                preferred_auth="password",
                login_timeout=3,
            ):
                _LOOPBACK_SSH_WORKS = True
        except (OSError, TimeoutError, asyncssh.Error):
            _LOOPBACK_SSH_WORKS = False
        finally:
            server.close()
            await server.wait_closed()
    if not _LOOPBACK_SSH_WORKS:
        pytest.skip("login to a local asyncssh server does not complete on this machine")


class _ProbeAuth(asyncssh.SSHServer):
    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return True

    def validate_password(self, username: str, password: str) -> bool:
        return True


class _Auth(asyncssh.SSHServer):
    def __init__(self, parent: "FakeSshd") -> None:
        self.parent = parent

    def begin_auth(self, username: str) -> bool:
        return True

    def password_auth_supported(self) -> bool:
        return self.parent.password is not None

    def validate_password(self, username: str, password: str) -> bool:
        return username == self.parent.user and password == self.parent.password

    def public_key_auth_supported(self) -> bool:
        return self.parent.authorized_key is not None

    def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        authorized = self.parent.authorized_key
        return (
            username == self.parent.user
            and authorized is not None
            and key.export_public_key() == authorized.export_public_key()
        )


class FakeSshd:
    def __init__(
        self,
        *,
        user: str = "deploy",
        password: str | None = None,
        authorized_key: asyncssh.SSHKey | None = None,
        replies: list[tuple[str, Reply]] | None = None,
        handler: Callable[[str], Reply] | None = None,
    ) -> None:
        self.user = user
        self.password = password
        self.authorized_key = authorized_key
        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.replies = replies or []
        self.handler = handler
        self.commands: list[str] = []
        self.uploads: dict[str, bytes] = {}
        self.shell_opened = False
        self.shell_input: list[bytes] = []
        self.port = 0
        self._server: Any = None

    @property
    def host_key_text(self) -> str:
        return self.host_key.export_public_key().decode().strip()

    @property
    def fingerprint(self) -> str:
        return self.host_key.get_fingerprint("sha256")

    def reply_for(self, command: str) -> Reply:
        if self.handler is not None:
            return self.handler(command)
        for pattern, reply in self.replies:
            if re.search(pattern, command):
                return reply
        return ("", "", 0)

    async def _process(self, process: asyncssh.SSHServerProcess[bytes]) -> None:
        command = process.command or ""
        if process.command is None:
            await self._shell(process)
            return
        self.commands.append(command)
        upload = re.search(r"cat > ('[^']*'|\S+)", command)
        if upload:
            data = await process.stdin.read()
            self.uploads[upload.group(1).strip("'")] = data
        stdout, stderr, code = self.reply_for(command)
        process.stdout.write(stdout.encode())
        process.stderr.write(stderr.encode())
        process.exit(code)

    async def _shell(self, process: asyncssh.SSHServerProcess[bytes]) -> None:
        """Оболочка-эхо: всё, что пришло, уходит обратно; `exit` и Enter закрывают её."""
        self.shell_opened = True
        while True:
            data = await process.stdin.read(1024)
            if not data:
                break
            self.shell_input.append(data)
            process.stdout.write(data)
            if data.strip() == b"exit":
                break
        process.exit(0)

    async def start(self) -> "FakeSshd":
        await _skip_if_loopback_ssh_is_broken()
        self._server = await asyncssh.create_server(
            lambda: _Auth(self),
            "127.0.0.1",
            0,
            server_host_keys=[self.host_key],
            process_factory=self._process,
            encoding=None,
        )
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def stop(self) -> None:
        self._server.close()
        await self._server.wait_closed()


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
