"""Серверы для деплоя агентов (9.14): создание, проверка, подтверждение отпечатка и деплой.

Доступ к серверу хранится зашифрованным (`credentials.py`) и расшифровывается только в момент
подключения; наружу (API, логи, журнал деплоя) он не выходит. Деплой идёт фоновой задачей со
своими короткими транзакциями: ход виден по `deploy_log`, а перезапуск координатора посреди
деплоя помечает его неудавшимся (`fail_interrupted_deploys`).
"""

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncssh
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coordinator.api.errors import ApiError
from coordinator.api.server_schemas import ServerAccess, ServerOut
from coordinator.config import Settings
from coordinator.credentials import CredentialsBox, CredentialsError
from coordinator.db.models import Server, Worker
from coordinator.domain.enums import ServerAuthType, ServerStatus
from coordinator.ssh import client, unit
from coordinator.ssh.artifact import AgentArtifact, ArtifactError, load_artifact
from coordinator.ssh.client import HostKey, SshError, SshTarget
from coordinator.ssh.deploy import DeploySpec, Verification, deploy_agent
from shared import logs

logger = logging.getLogger("coordinator.servers")

VERIFY_POLL_S = 2.0
ONLINE_STATUS = "online"


class ServerFlowError(ApiError):
    """Ошибка сценария с кодом и HTTP-статусом для API. Текст без секретов."""


def credentials_box(settings: Settings) -> CredentialsBox:
    if settings.credentials_key is None:
        raise ServerFlowError(
            503,
            "credentials_disabled",
            "CREDENTIALS_KEY is not set: the servers page is switched off",
        )
    return CredentialsBox(settings.credentials_key.get_secret_value())


def validate_access(access: ServerAccess) -> None:
    """Ключ должен читаться (формат и фраза), иначе ошибка выяснится только при деплое."""
    if access.auth_type is not ServerAuthType.KEY:
        return
    secret = access.as_secret()
    try:
        asyncssh.import_private_key(secret["private_key"], secret.get("passphrase"))
    except (asyncssh.KeyImportError, asyncssh.KeyEncryptionError, ValueError):
        raise ServerFlowError(
            422,
            "bad_key",
            "the private key cannot be read: wrong format, or a missing/wrong passphrase",
        ) from None


def effective_agent_settings(settings: Settings, own: dict[str, Any] | None) -> dict[str, str]:
    """Настройки агента для agent.env: умолчания из .env, поверх них значения сервера."""
    return validate_agent_settings({**settings.agent_defaults, **(own or {})})


def validate_agent_settings(raw: dict[str, Any]) -> dict[str, str]:
    try:
        return unit.validate_agent_settings(dict(raw))
    except unit.SettingsError as exc:
        raise ServerFlowError(422, "invalid_agent_settings", str(exc)) from None


def target_of(server: Server, box: CredentialsBox) -> SshTarget:
    try:
        secret = box.decrypt(server.secret_enc)
    except CredentialsError as exc:
        raise ServerFlowError(500, "credentials_unreadable", str(exc)) from None
    return SshTarget(server.host, server.port, server.ssh_user, server.auth_type, secret)


def latest_artifact(settings: Settings) -> AgentArtifact | None:
    try:
        return load_artifact(settings.agent_dist_dir)
    except ArtifactError:
        return None


def server_out(server: Server, latest_version: str | None) -> ServerOut:
    return ServerOut(
        id=server.id,
        name=server.name,
        host=server.host,
        port=server.port,
        ssh_user=server.ssh_user,
        auth_type=server.auth_type,
        threads=server.threads,
        agent_settings=server.agent_settings or {},
        status=server.status,
        host_key_fingerprint=server.host_key_fingerprint,
        host_key_confirmed=server.host_key_confirmed_at is not None,
        pending_fingerprint=server.pending_fingerprint,
        check_info=server.check_info,
        checked_at=server.checked_at,
        agent_version=server.agent_version,
        latest_version=latest_version,
        deployed_at=server.deployed_at,
        deploy_log=(server.deploy_log or "").splitlines(),
        last_error=server.last_error,
        worker_id=server.worker_id,
        created_at=server.created_at,
        updated_at=server.updated_at,
    )


def _clean(message: str) -> str:
    return logs.mask_text(message)[:1000]


async def ensure_name_is_free(session: AsyncSession, name: str) -> None:
    """Имя сервера становится именем агента: нельзя занять имя работающего агента."""
    if await session.scalar(select(Server.id).where(Server.name == name)) is not None:
        raise ServerFlowError(409, "name_taken", f"a server named {name} already exists")
    status = await session.scalar(select(Worker.status).where(Worker.name == name))
    if status is not None and status.value == ONLINE_STATUS:
        raise ServerFlowError(
            409, "agent_name_in_use", f"an agent named {name} is online and would be taken over"
        )


# --- проверка и отпечаток хоста ---


def _remember_failure(server: Server, message: str) -> None:
    server.last_error = _clean(message)
    if server.status is not ServerStatus.DEPLOYED:
        server.status = ServerStatus.FAILED


def _set_pending(server: Server, found: HostKey) -> None:
    server.pending_host_key = found.public_key
    server.pending_fingerprint = found.fingerprint


async def check_server(session: AsyncSession, server: Server, box: CredentialsBox) -> None:
    """Проверка соединения и требований. Итог записывается в строку сервера (статус и ошибка)."""
    if server.status is ServerStatus.DEPLOYING:
        raise ServerFlowError(409, "deploy_in_progress", "a deploy is running on this server")
    target = target_of(server, box)
    try:
        found = await client.fetch_host_key(server.host, server.port)
    except SshError as exc:
        _remember_failure(server, exc.message)
        return
    if server.host_key is None:
        _set_pending(server, found)
        server.last_error = None
        if server.status is not ServerStatus.DEPLOYED:
            server.status = ServerStatus.NEW
        return
    if found.fingerprint != server.host_key_fingerprint:
        _set_pending(server, found)
        _remember_failure(
            server,
            f"the host key changed: the server offers {found.fingerprint}, "
            f"confirmed {server.host_key_fingerprint}. Confirm the new key only if you expect it",
        )
        return
    server.pending_host_key = server.pending_fingerprint = None
    try:
        async with await client.connect(target, server.host_key) as conn:
            result = await client.check_server(conn, target)
    except SshError as exc:
        _remember_failure(server, exc.message)
        return
    server.check_info = {**result.info, "problems": result.problems, "warnings": result.warnings}
    server.checked_at = datetime.now(UTC)
    if result.ok:
        server.last_error = None
        if server.status in (ServerStatus.NEW, ServerStatus.FAILED):
            server.status = ServerStatus.CHECKED
    else:
        _remember_failure(server, "; ".join(result.problems))


def trust_host_key(server: Server, fingerprint: str) -> None:
    """Человек подтвердил отпечаток, который видел в интерфейсе (он должен совпасть с ожидающим)."""
    if server.pending_host_key is None or server.pending_fingerprint is None:
        raise ServerFlowError(409, "nothing_to_confirm", "run the check first: no host key waits")
    if fingerprint != server.pending_fingerprint:
        raise ServerFlowError(
            409, "fingerprint_changed", "the host key differs from the one you saw: check again"
        )
    server.host_key = server.pending_host_key
    server.host_key_fingerprint = server.pending_fingerprint
    server.host_key_confirmed_at = datetime.now(UTC)
    server.pending_host_key = server.pending_fingerprint = None
    server.last_error = None
    if server.status is ServerStatus.FAILED:
        server.status = ServerStatus.NEW


# --- деплой ---


async def begin_deploy(
    factory: async_sessionmaker[AsyncSession], settings: Settings, server_id: int
) -> None:
    """Проверки и перевод в `deploying` одной короткой транзакцией (повторный запуск отсекается)."""
    if settings.agent_enrollment_key is None:
        raise ServerFlowError(503, "enrollment_disabled", "AGENT_ENROLLMENT_KEY is not set")
    if latest_artifact(settings) is None:
        raise ServerFlowError(503, "artifact_missing", "the agent package is not in this image")
    ca = settings.agent_ca_file
    if ca is None or not await asyncio.to_thread(Path(ca).is_file):
        raise ServerFlowError(503, "ca_missing", "the CA certificate for agents is not available")
    box = credentials_box(settings)
    async with factory() as session, session.begin():
        server = await session.get(Server, server_id, with_for_update=True)
        if server is None:
            raise ServerFlowError(404, "server_not_found", f"server {server_id} not found")
        if server.status is ServerStatus.DEPLOYING:
            raise ServerFlowError(409, "deploy_in_progress", "a deploy is already running")
        if server.host_key is None or server.host_key_confirmed_at is None:
            raise ServerFlowError(
                409, "host_key_unconfirmed", "confirm the host key fingerprint first"
            )
        validate_agent_settings(server.agent_settings or {})
        target_of(server, box)  # доступ должен расшифровываться: ошибка сразу, а не в фоне
        server.status = ServerStatus.DEPLOYING
        server.deploy_log = ""
        server.last_error = None


async def _append_log(factory: async_sessionmaker[AsyncSession], server_id: int, line: str) -> None:
    async with factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE servers SET deploy_log = coalesce(deploy_log, '') || :line || E'\\n' "
                "WHERE id = :id"
            ),
            {"line": _clean(line), "id": server_id},
        )


async def _await_registration(
    factory: async_sessionmaker[AsyncSession], name: str, since: datetime, timeout_s: float
) -> Verification:
    """Ждёт, пока агент с этим именем зарегистрируется и пришлёт heartbeat после начала деплоя."""
    deadline = asyncio.get_running_loop().time() + timeout_s
    while True:
        async with factory() as session:
            row = (
                await session.execute(
                    select(Worker.version, Worker.last_heartbeat).where(Worker.name == name)
                )
            ).first()
        if row is not None and row[1] is not None and row[1] >= since:
            return Verification(registered=True, version=row[0])
        if asyncio.get_running_loop().time() >= deadline:
            return Verification(
                registered=False, detail=f"the agent did not register within {timeout_s:.0f} s"
            )
        await asyncio.sleep(VERIFY_POLL_S)


async def run_deploy(
    factory: async_sessionmaker[AsyncSession], settings: Settings, server_id: int
) -> None:
    """Фоновая задача деплоя. Любой исход записывается в сервер; исключения наружу не уходят."""
    box = credentials_box(settings)
    started = datetime.now(UTC)
    try:
        async with factory() as session:
            server = await session.get(Server, server_id)
            assert server is not None
            target = target_of(server, box)
            pinned = server.host_key or ""
            env_settings = effective_agent_settings(settings, server.agent_settings)
            env = unit.AgentEnv(
                name=server.name,
                threads=server.threads,
                coordinator_url=settings.agent_coordinator_url,
                enrollment_key=(
                    settings.agent_enrollment_key.get_secret_value()
                    if settings.agent_enrollment_key
                    else ""
                ),
                settings=env_settings,
                s3=settings.agent_s3,
            )
            name = server.name
        artifact = load_artifact(settings.agent_dist_dir)
        assert settings.agent_ca_file is not None
        spec = DeploySpec(
            env=env,
            ca_pem=await asyncio.to_thread(Path(settings.agent_ca_file).read_bytes),
            artifact=artifact,
        )

        async def progress(line: str) -> None:
            await _append_log(factory, server_id, line)

        async def verify() -> Verification:
            return await _await_registration(
                factory, name, started, settings.deploy_register_timeout_s
            )

        result = await deploy_agent(target, pinned, spec, progress, verify)
        async with factory() as session, session.begin():
            worker_id = await session.scalar(select(Worker.id).where(Worker.name == name))
            await session.execute(
                update(Server)
                .where(Server.id == server_id)
                .values(
                    status=ServerStatus.DEPLOYED,
                    agent_version=result.version,
                    deployed_at=datetime.now(UTC),
                    worker_id=worker_id,
                    last_error=None,
                )
            )
    except asyncio.CancelledError:
        await _fail(factory, server_id, "the deploy was cancelled (the coordinator is stopping)")
        raise
    except SshError as exc:
        await _fail(factory, server_id, exc.message)
    except Exception as exc:  # неожиданная ошибка не должна оставить сервер в `deploying`
        logger.exception("deploy of server %d crashed: %s", server_id, type(exc).__name__)
        await _fail(factory, server_id, f"internal error: {type(exc).__name__}")


async def _fail(factory: async_sessionmaker[AsyncSession], server_id: int, message: str) -> None:
    # сначала строка в журнале, потом статус: кто увидел `failed`, видит и причину в журнале
    await _append_log(factory, server_id, f"failed: {message}")
    async with factory() as session, session.begin():
        await session.execute(
            update(Server)
            .where(Server.id == server_id)
            .values(status=ServerStatus.FAILED, last_error=_clean(message))
        )


async def fail_interrupted_deploys(factory: async_sessionmaker[AsyncSession]) -> int:
    """После перезапуска координатора деплой, шедший в фоне, не продолжается: помечаем его."""
    async with factory() as session, session.begin():
        result = await session.execute(
            update(Server)
            .where(Server.status == ServerStatus.DEPLOYING)
            .values(
                status=ServerStatus.FAILED, last_error="the deploy was interrupted by a restart"
            )
        )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]
