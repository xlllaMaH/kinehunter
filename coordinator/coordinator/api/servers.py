"""API серверов для деплоя агентов (9.14). Только admin: тут хранится доступ к чужим машинам.

Пароль и ключ только принимаются (и сразу шифруются), ответ их не содержит. Порядок работы
такой: добавить сервер, «проверить» (хост показывает отпечаток, человек подтверждает его), снова
«проверить» (соединение и требования), «развернуть» (фоновый деплой, ход виден в `deploy_log`).
"""

import asyncio
import logging

from fastapi import APIRouter, Request, status
from sqlalchemy import select

from coordinator.api.deps import RequireAdmin, SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.server_schemas import (
    ServerCreateRequest,
    ServerOut,
    ServerPatchRequest,
    TrustHostKeyRequest,
)
from coordinator.config import Settings
from coordinator.db.models import Server
from coordinator.domain.enums import ServerStatus
from coordinator.services import servers as service

logger = logging.getLogger("coordinator.servers")

router = APIRouter(prefix="/api/servers", tags=["servers"], dependencies=[RequireAdmin])


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _latest_version(request: Request) -> str | None:
    """Версия агента в образе (читается один раз: файлы не меняются, пока координатор работает)."""
    state = request.app.state
    if not hasattr(state, "agent_latest_version"):
        artifact = service.latest_artifact(_settings(request))
        state.agent_latest_version = None if artifact is None else artifact.version
    version: str | None = state.agent_latest_version
    return version


def _out(request: Request, server: Server) -> ServerOut:
    return service.server_out(server, _latest_version(request))


async def _get(session: SessionDep, server_id: int) -> Server:
    server = await session.get(Server, server_id)
    if server is None:
        raise ApiError(404, "server_not_found", f"server {server_id} not found")
    return server


@router.get("", response_model=list[ServerOut])
async def list_servers(request: Request, session: SessionDep) -> list[ServerOut]:
    rows = (await session.scalars(select(Server).order_by(Server.name))).all()
    return [_out(request, s) for s in rows]


@router.post("", response_model=ServerOut, status_code=status.HTTP_201_CREATED)
async def create_server(
    body: ServerCreateRequest, request: Request, session: SessionDep
) -> ServerOut:
    """Добавляет сервер. Доступ шифруется ключом CREDENTIALS_KEY и больше не показывается."""
    box = service.credentials_box(_settings(request))
    service.validate_access(body)
    settings = service.validate_agent_settings(dict(body.agent_settings))
    await service.ensure_name_is_free(session, body.name)
    user = getattr(request.state, "audit_user", None)
    server = Server(
        name=body.name,
        host=body.host,
        port=body.port,
        ssh_user=body.ssh_user,
        auth_type=body.auth_type,
        secret_enc=box.encrypt(body.as_secret()),
        threads=body.threads,
        agent_settings=settings,
        created_by=None if user is None else user.id,
    )
    session.add(server)
    await session.flush()
    await session.refresh(server)
    return _out(request, server)


@router.get("/{server_id}", response_model=ServerOut)
async def get_server(server_id: int, request: Request, session: SessionDep) -> ServerOut:
    return _out(request, await _get(session, server_id))


@router.patch("/{server_id}", response_model=ServerOut)
async def patch_server(
    server_id: int, body: ServerPatchRequest, request: Request, session: SessionDep
) -> ServerOut:
    """Меняет адрес, пользователя, потоки, настройки агента или доступ. Смена адреса или порта
    сбрасывает подтверждённый отпечаток: это другая машина, её нужно подтвердить заново."""
    server = await _get(session, server_id)
    if server.status is ServerStatus.DEPLOYING:
        raise ApiError(409, "deploy_in_progress", "a deploy is running on this server")
    address_changed = (body.host is not None and body.host != server.host) or (
        body.port is not None and body.port != server.port
    )
    if body.host is not None:
        server.host = body.host
    if body.port is not None:
        server.port = body.port
    if body.ssh_user is not None:
        server.ssh_user = body.ssh_user
    if body.threads is not None:
        server.threads = body.threads
    if body.agent_settings is not None:
        server.agent_settings = service.validate_agent_settings(dict(body.agent_settings))
    if body.access is not None:
        box = service.credentials_box(_settings(request))
        service.validate_access(body.access)
        server.secret_enc = box.encrypt(body.access.as_secret())
        server.auth_type = body.access.auth_type
    if address_changed:
        server.host_key = server.host_key_fingerprint = server.host_key_confirmed_at = None
        server.pending_host_key = server.pending_fingerprint = None
        server.check_info = server.checked_at = None
        server.status = ServerStatus.NEW
    await session.flush()
    await session.refresh(server)
    return _out(request, server)


@router.delete("/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_server(server_id: int, session: SessionDep) -> None:
    """Забывает сервер и его доступ. Установленный агент на машине остаётся работать."""
    server = await _get(session, server_id)
    if server.status is ServerStatus.DEPLOYING:
        raise ApiError(409, "deploy_in_progress", "a deploy is running on this server")
    await session.delete(server)


@router.post("/{server_id}/check", response_model=ServerOut)
async def check_server(server_id: int, request: Request, session: SessionDep) -> ServerOut:
    """Показывает отпечаток хоста (если он не подтверждён) или проверяет соединение и требования.
    Результат (в том числе ошибка входа) в самом сервере: статус, `last_error`, `check_info`."""
    server = await _get(session, server_id)
    box = service.credentials_box(_settings(request))
    await service.check_server(session, server, box)
    await session.flush()
    await session.refresh(server)
    return _out(request, server)


@router.post("/{server_id}/trust-host-key", response_model=ServerOut)
async def trust_host_key(
    server_id: int, body: TrustHostKeyRequest, request: Request, session: SessionDep
) -> ServerOut:
    """Человек подтверждает отпечаток, который увидел в интерфейсе. Без этого деплоя нет."""
    server = await _get(session, server_id)
    service.trust_host_key(server, body.fingerprint)
    await session.flush()
    await session.refresh(server)
    return _out(request, server)


@router.post("/{server_id}/deploy", response_model=ServerOut, status_code=status.HTTP_202_ACCEPTED)
async def deploy_server(server_id: int, request: Request) -> ServerOut:
    """Запускает деплой (или обновление) агента в фоне и сразу отвечает; ход виден в
    `deploy_log`, итог в `status` (deployed или failed)."""
    app = request.app
    settings = _settings(request)
    factory = app.state.session_factory
    await service.begin_deploy(factory, settings, server_id)
    task = asyncio.create_task(service.run_deploy(factory, settings, server_id))
    tasks: set[asyncio.Task[None]] = app.state.deploy_tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    async with factory() as session:
        server = await session.get(Server, server_id)
        assert server is not None
        return _out(request, server)
