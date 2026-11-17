"""SSH-клиент координатора на asyncssh (9.12): подключение с пином отпечатка, команды, файлы.

Правила, которые держит этот модуль, а не вызывающий код:
- отпечаток хоста сверяется всегда: соединение с неподтверждённым или изменившимся ключом
  хоста не открывается (`HostKeyMismatchError`), «верить при первом подключении» делает только
  человек в интерфейсе;
- ~/.ssh/config, ssh-agent и чужие ключи не используются: только данные этого сервера;
- тексты ошибок не содержат пароля, ключа и вывода команд с секретами;
- команды собираются в коде из фиксированных кусков, всё подставляемое проходит `shlex.quote`.
"""

import asyncio
import logging
import shlex
from dataclasses import dataclass, field
from typing import Any

import asyncssh

from coordinator.domain.enums import ServerAuthType

logger = logging.getLogger("coordinator.ssh")

CONNECT_TIMEOUT_S = 10
COMMAND_TIMEOUT_S = 120
MIN_PYTHON = (3, 12)


class SshError(Exception):
    """Ошибка SSH с коротким кодом для API и понятным текстом без секретов."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class HostKeyMismatchError(SshError):
    """Сервер показал не тот ключ, что подтверждён (или ключа ещё нет)."""

    def __init__(self, fingerprint: str, public_key: str, *, expected: str | None) -> None:
        text = (
            f"host key changed: the server offers {fingerprint}, expected {expected}"
            if expected
            else f"host key {fingerprint} is not confirmed"
        )
        super().__init__("host_key_mismatch", text)
        self.fingerprint = fingerprint
        self.public_key = public_key


@dataclass(frozen=True)
class SshTarget:
    host: str
    port: int
    user: str
    auth: ServerAuthType
    # {"password": ...} или {"private_key": ..., "passphrase": ...}
    secret: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class HostKey:
    public_key: str  # "ssh-ed25519 AAAA..."
    fingerprint: str  # "SHA256:..."


@dataclass(frozen=True)
class CommandResult:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0


def host_key_of(key: asyncssh.SSHKey) -> HostKey:
    return HostKey(
        public_key=key.export_public_key().decode().strip(),
        fingerprint=key.get_fingerprint("sha256"),
    )


async def fetch_host_key(host: str, port: int) -> HostKey:
    """Ключ, который хост показывает при подключении (без входа): для подтверждения человеком."""
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT_S):
            key = await asyncssh.get_server_host_key(host, port, config=None)
    except (OSError, TimeoutError, asyncssh.Error) as exc:
        raise _translate(exc) from None
    if key is None:
        raise SshError("no_host_key", "the server did not present a host key")
    return host_key_of(key)


def _known_hosts_for(target: SshTarget, public_key: str) -> bytes:
    # порт 22 записывается без скобок, остальные в виде [host]:port (формат OpenSSH)
    pattern = target.host if target.port == 22 else f"[{target.host}]:{target.port}"
    return f"{pattern} {public_key}\n".encode()


def _translate(exc: BaseException) -> SshError:
    """Понятная ошибка вместо внутренней: без текста, который может содержать секреты."""
    if isinstance(exc, asyncssh.PermissionDenied):
        return SshError("auth_failed", "the server rejected the login or the password/key")
    if isinstance(exc, TimeoutError | asyncio.TimeoutError):
        return SshError("timeout", "the server did not answer in time")
    if isinstance(exc, ConnectionRefusedError):
        return SshError("unreachable", "connection refused: is SSH running on that port?")
    if isinstance(exc, OSError):
        return SshError("unreachable", "cannot reach the server (network or address error)")
    if isinstance(exc, asyncssh.KeyImportError | asyncssh.KeyEncryptionError):
        return SshError("bad_key", "the private key cannot be read (wrong format or passphrase)")
    if isinstance(exc, asyncssh.ConnectionLost | asyncssh.DisconnectError):
        return SshError("disconnected", "the server closed the connection")
    return SshError("ssh_error", f"SSH error: {type(exc).__name__}")


def _client_options(target: SshTarget) -> dict[str, Any]:
    options: dict[str, Any] = {
        "username": target.user,
        "config": None,  # ~/.ssh/config не читаем
        "agent_path": None,  # ssh-agent не используем
        "client_keys": None,
        "connect_timeout": CONNECT_TIMEOUT_S,
        "login_timeout": CONNECT_TIMEOUT_S,
        "keepalive_interval": 15,
    }
    if target.auth is ServerAuthType.PASSWORD:
        options["password"] = target.secret.get("password", "")
        options["preferred_auth"] = "password,keyboard-interactive"
    else:
        pem = target.secret.get("private_key", "")
        passphrase = target.secret.get("passphrase") or None
        options["client_keys"] = [asyncssh.import_private_key(pem, passphrase)]
        options["preferred_auth"] = "publickey"
    return options


async def connect(target: SshTarget, pinned_host_key: str | None) -> asyncssh.SSHClientConnection:
    """Соединение с проверкой пина. Без `pinned_host_key` соединение не открывается."""
    if not pinned_host_key:
        found = await fetch_host_key(target.host, target.port)
        raise HostKeyMismatchError(found.fingerprint, found.public_key, expected=None)
    try:
        options = _client_options(target)
        return await asyncssh.connect(
            target.host,
            target.port,
            known_hosts=_known_hosts_for(target, pinned_host_key),
            **options,
        )
    except asyncssh.HostKeyNotVerifiable:
        found = await fetch_host_key(target.host, target.port)
        raise HostKeyMismatchError(
            found.fingerprint, found.public_key, expected=_fingerprint_of_text(pinned_host_key)
        ) from None
    except (OSError, TimeoutError, ValueError, asyncssh.Error) as exc:
        # ValueError: KeyImportError и KeyEncryptionError (неверный формат ключа или фраза)
        raise _translate(exc) from None


def _fingerprint_of_text(public_key: str) -> str:
    return asyncssh.import_public_key(public_key).get_fingerprint("sha256")


async def run(
    conn: asyncssh.SSHClientConnection,
    command: str,
    *,
    stdin: bytes | None = None,
    limit_s: float = COMMAND_TIMEOUT_S,
) -> CommandResult:
    """Выполняет готовую команду; код возврата не исключение, решает вызывающий."""
    try:
        result = await conn.run(command, check=False, input=stdin, timeout=limit_s, encoding=None)
    except (OSError, TimeoutError, asyncssh.Error) as exc:
        raise _translate(exc) from None
    return CommandResult(
        code=result.exit_status if result.exit_status is not None else -1,
        stdout=_text(result.stdout),
        stderr=_text(result.stderr),
    )


def _text(data: str | bytes | None) -> str:
    if data is None:
        return ""
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data


def sudo(target: SshTarget) -> str:
    """Приставка для команд с правами root: у root она не нужна, у остальных беспарольный sudo."""
    return "" if target.user == "root" else "sudo -n "


async def put_file(
    conn: asyncssh.SSHClientConnection, data: bytes, remote_path: str, *, mode: str = "0644"
) -> None:
    """Кладёт файл через stdin (без SFTP: он на серверах бывает выключен)."""
    quoted = shlex.quote(remote_path)
    result = await run(conn, f"umask 077 && cat > {quoted} && chmod {mode} {quoted}", stdin=data)
    if not result.ok:
        raise SshError(
            "upload_failed", f"cannot write {remote_path}: {result.stderr.strip()[:200]}"
        )


@dataclass
class ServerCheck:
    """Итог проверки сервера: что есть, что мешает деплою (`problems`) и что стоит знать."""

    info: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def _parse_python(version_line: str) -> tuple[int, int] | None:
    parts = version_line.strip().split()
    if len(parts) >= 2 and parts[0] == "Python":
        numbers = parts[1].split(".")
        if len(numbers) >= 2 and numbers[0].isdigit() and numbers[1].isdigit():
            return int(numbers[0]), int(numbers[1])
    return None


async def check_server(conn: asyncssh.SSHClientConnection, target: SshTarget) -> ServerCheck:
    """Что есть на сервере и хватает ли для деплоя: Python 3.12+, venv, systemd, sudo, место."""
    check = ServerCheck()
    prefix = sudo(target)

    os_result = await run(conn, '. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME"; uname -m')
    lines = [line for line in os_result.stdout.splitlines() if line.strip()]
    check.info["os"] = lines[0] if lines else "unknown"
    check.info["arch"] = lines[-1] if len(lines) > 1 else "unknown"

    python = await run(conn, "python3 --version 2>&1")
    version = _parse_python(python.stdout) if python.ok else None
    check.info["python"] = python.stdout.strip() if python.ok else None
    if version is None:
        check.problems.append("python3 is not installed")
    elif version < MIN_PYTHON:
        check.problems.append(
            f"Python {version[0]}.{version[1]} is too old: the agent needs "
            f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer"
        )
    else:
        venv = await run(conn, 'python3 -c "import venv, ensurepip"')
        check.info["venv"] = venv.ok
        if not venv.ok:
            check.problems.append("Python venv/ensurepip is missing (install python3-venv)")

    privileged = await run(conn, f"{prefix}true")
    check.info["root_access"] = privileged.ok
    if not privileged.ok:
        check.problems.append(
            "the user needs root or passwordless sudo (sudo -n true failed)"
            if target.user != "root"
            else "root access failed"
        )

    systemd = await run(conn, f"{prefix}systemctl is-system-running 2>&1")
    state = systemd.stdout.strip()
    check.info["systemd"] = state or None
    if state not in {"running", "degraded"}:
        check.problems.append("systemd is not running on this server")

    ffmpeg = await run(conn, "ffmpeg -version 2>&1 | head -1")
    check.info["ffmpeg"] = ffmpeg.stdout.strip() or None
    if not ffmpeg.stdout.strip().lower().startswith("ffmpeg version"):
        check.warnings.append("ffmpeg is missing: HLS downloads that need merging will fail")

    disk = await run(conn, "df -Pk /var/lib 2>/dev/null | tail -1")
    fields = disk.stdout.split()
    if len(fields) >= 4 and fields[3].isdigit():
        free_mb = int(fields[3]) // 1024
        check.info["disk_free_mb"] = free_mb
        if free_mb < 1024:
            check.warnings.append(f"only {free_mb} MB free in /var/lib")
    return check
