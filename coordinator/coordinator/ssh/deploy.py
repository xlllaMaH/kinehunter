"""Деплой агента на сервер по SSH (9.03): venv, зависимости по хешам, настройки и systemd-юнит.

Порядок шагов (каждый пишет строку прогресса, ошибка останавливает деплой):
1. соединение с проверкой отпечатка и проверка сервера (Python 3.12+, venv, systemd, root/sudo);
2. временная папка `0700`, в неё wheel-файлы, requirements, CA, настройки и юнит;
3. новый venv рядом со старым (`venv.new`), зависимости с `--require-hashes`, затем wheel агента;
4. агент останавливается, `venv.new` встаёт на место `venv` (старый остаётся как `venv.old`),
   на месте настройки (`0600`, ключ регистрации только в файле) и юнит, агент запускается;
5. проверка: служба активна и агент зарегистрировался с нужной версией; иначе возврат на старый
   venv, если он был.
Секреты (ключ регистрации) уходят только через stdin во временный файл и не попадают ни в
командные строки, ни в журнал деплоя.
"""

import asyncio
import logging
import posixpath
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import asyncssh

from coordinator.ssh import client, unit
from coordinator.ssh.artifact import AgentArtifact
from coordinator.ssh.client import CommandResult, SshError, SshTarget

logger = logging.getLogger("coordinator.deploy")

Progress = Callable[[str], Awaitable[None]]

PIP_TIMEOUT_S = 900
SERVICE_START_WAIT_S = 6


class DeployError(SshError):
    """Деплой остановлен на шаге: `step` называет шаг, текст понятен человеку."""

    def __init__(self, step: str, message: str) -> None:
        super().__init__("deploy_failed", f"{step}: {message}")
        self.step = step


@dataclass(frozen=True)
class Verification:
    """Итог проверки регистрации агента в координаторе (её делает вызывающий код по БД)."""

    registered: bool
    version: str | None = None
    detail: str = ""


Verify = Callable[[], Awaitable[Verification]]


@dataclass(frozen=True)
class DeploySpec:
    env: unit.AgentEnv
    ca_pem: bytes
    artifact: AgentArtifact
    sandbox: bool | None = None  # None: решить по серверу (контейнеры без изоляции)


@dataclass
class DeployResult:
    version: str
    log: list[str] = field(default_factory=list)


def _tail(text: str, lines: int = 6) -> str:
    return " | ".join(text.strip().splitlines()[-lines:])[:500]


class _Session:
    """Одно подключение с удобными шагами: команда с проверкой, sudo, журнал."""

    def __init__(
        self, conn: asyncssh.SSHClientConnection, target: SshTarget, progress: Progress
    ) -> None:
        self.conn = conn
        self.target = target
        self.progress = progress
        self.log: list[str] = []
        self.sudo = client.sudo(target)

    async def say(self, line: str) -> None:
        self.log.append(line)
        await self.progress(line)

    async def run(
        self, step: str, command: str, *, limit_s: float = client.COMMAND_TIMEOUT_S
    ) -> CommandResult:
        result = await client.run(self.conn, command, limit_s=limit_s)
        if not result.ok:
            raise DeployError(step, _tail(result.stderr or result.stdout) or f"exit {result.code}")
        return result

    async def root(self, step: str, command: str, **kwargs: float) -> CommandResult:
        return await self.run(step, f"{self.sudo}{command}", **kwargs)


async def deploy_agent(
    target: SshTarget,
    pinned_host_key: str,
    spec: DeploySpec,
    progress: Progress,
    verify: Verify,
) -> DeployResult:
    """Ставит или обновляет агента. Бросает DeployError (или SshError при сбое соединения)."""
    async with await client.connect(target, pinned_host_key) as conn:
        session = _Session(conn, target, progress)
        say = session.say

        await say("checking the server")
        check = await client.check_server(conn, target)
        if not check.ok:
            raise DeployError("check", "; ".join(check.problems))
        for warning in check.warnings:
            await say(f"warning: {warning}")

        sandbox = spec.sandbox
        if sandbox is None:
            container = await client.run(conn, "systemd-detect-virt --container --quiet")
            sandbox = not container.ok  # ноль значит «внутри контейнера»: изоляция недоступна

        tmp = (await session.run("upload", "mktemp -d /tmp/vd-deploy.XXXXXXXX")).stdout.strip()
        if not tmp.startswith("/tmp/vd-deploy."):
            raise DeployError("upload", "cannot create a temporary directory")
        try:
            await _upload(session, tmp, spec, sandbox)
            await _install(session, tmp, spec)
            await _verify(session, spec, verify)
        finally:
            await client.run(conn, f"rm -rf {shlex.quote(tmp)}")
        await say(f"agent {spec.artifact.version} is running")
        return DeployResult(version=spec.artifact.version, log=session.log)


async def _upload(session: _Session, tmp: str, spec: DeploySpec, sandbox: bool) -> None:
    await session.say("uploading the agent and its settings")
    artifact = spec.artifact
    for name, data in artifact.wheels.items():
        await client.put_file(session.conn, data, posixpath.join(tmp, name))
    await client.put_file(session.conn, artifact.requirements, f"{tmp}/requirements.txt")
    await client.put_file(session.conn, spec.ca_pem, f"{tmp}/ca.crt")
    await client.put_file(
        session.conn, unit.render_env(spec.env).encode(), f"{tmp}/agent.env", mode="0600"
    )
    await client.put_file(session.conn, unit.render_unit(sandbox=sandbox).encode(), f"{tmp}/unit")


async def _install(session: _Session, tmp: str, spec: DeploySpec) -> None:
    say, root = session.say, session.root
    q = shlex.quote
    artifact = spec.artifact

    await say("creating the agent user and directories")
    user_command = (
        f"id -u {unit.USER} >/dev/null 2>&1 || useradd --system --user-group "
        f"--home-dir /var/lib/vd-agent --create-home "
        f'--shell "$(command -v nologin || echo /bin/false)" {unit.USER}'
    )
    await root("user", f"sh -c {q(user_command)}")
    # цепочка `a && b && c` под одним sudo: без sh -c root получила бы только первая команда
    directories = (
        f"install -d -m 0755 {unit.OPT_DIR} && "
        f"install -d -m 0750 -o root -g {unit.USER} {unit.CONFIG_DIR} && "
        f"install -d -m 0750 -o {unit.USER} -g {unit.USER} {unit.DATA_DIR}"
    )
    await root("directories", f"sh -c {q(directories)}")

    await say("creating a Python environment and installing hashed dependencies")
    new_venv = f"{unit.VENV_DIR}.new"
    await root("venv", f"rm -rf {new_venv}")
    await root("venv", f"python3 -m venv {new_venv}")
    pip = f"{new_venv}/bin/pip"
    await root(
        "dependencies",
        f"{pip} install --no-cache-dir --disable-pip-version-check --require-hashes "
        f"-r {tmp}/requirements.txt",
        limit_s=PIP_TIMEOUT_S,
    )
    wheels = " ".join(q(f"{tmp}/{name}") for name in sorted(artifact.wheels))
    await root(
        "agent",
        f"{pip} install --no-cache-dir --disable-pip-version-check --no-deps "
        f"--force-reinstall {wheels}",
        limit_s=PIP_TIMEOUT_S,
    )
    await root("agent", f"{new_venv}/bin/python -c 'import agent.main'")

    await say("switching to the new version")
    await root("stop", f"sh -c {q(f'systemctl stop {unit.SERVICE} 2>/dev/null || true')}")
    swap_command = (
        f"rm -rf {unit.VENV_DIR}.old; "
        f"if [ -d {unit.VENV_DIR} ]; then mv {unit.VENV_DIR} {unit.VENV_DIR}.old; fi; "
        f"mv {new_venv} {unit.VENV_DIR}"
    )
    await root("swap", f"sh -c {q(swap_command)}")
    await root("config", f"install -m 0600 -o root -g root {tmp}/agent.env {unit.ENV_FILE}")
    await root("config", f"install -m 0644 -o root -g root {tmp}/ca.crt {unit.CA_FILE}")
    await root("unit", f"install -m 0644 -o root -g root {tmp}/unit {unit.UNIT_PATH}")
    await root("unit", "systemctl daemon-reload")
    await root("start", f"systemctl enable {unit.SERVICE}")
    await root("start", f"systemctl restart {unit.SERVICE}")


async def _rollback(session: _Session) -> None:
    """Возврат на прежний venv, если он остался после замены."""
    script = (
        f"if [ -d {unit.VENV_DIR}.old ]; then systemctl stop {unit.SERVICE}; "
        f"rm -rf {unit.VENV_DIR}; mv {unit.VENV_DIR}.old {unit.VENV_DIR}; "
        f"systemctl start {unit.SERVICE}; echo restored; fi"
    )
    result = await client.run(session.conn, f"{session.sudo}sh -c {shlex.quote(script)}")
    if "restored" in result.stdout:
        await session.say("the previous version was restored")


async def _verify(session: _Session, spec: DeploySpec, verify: Verify) -> None:
    await session.say("waiting for the service and the registration")
    await asyncio.sleep(SERVICE_START_WAIT_S)
    active = await client.run(session.conn, f"{session.sudo}systemctl is-active {unit.SERVICE}")
    if active.stdout.strip() != "active":
        logs = await client.run(
            session.conn, f"{session.sudo}journalctl -u {unit.SERVICE} -n 15 --no-pager 2>&1"
        )
        await _rollback(session)
        state = active.stdout.strip() or "not running"
        raise DeployError("start", f"the service is {state}: {_tail(logs.stdout, 4)}")
    outcome = await verify()
    if not outcome.registered:
        await _rollback(session)
        raise DeployError("register", outcome.detail or "the agent did not register in time")
    if outcome.version != spec.artifact.version:
        await _rollback(session)
        raise DeployError(
            "version",
            f"the agent reports version {outcome.version}, expected {spec.artifact.version}",
        )
