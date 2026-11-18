"""`WS /api/servers/{id}/terminal`: SSH-терминал сервера в браузере (9.06, 9.07).

SSH-сессию держит координатор, браузер получает только поток данных: ключи и пароли в браузер не
попадают. Вход только у admin по cookie входа; поскольку у WebSocket нет заголовка CSRF, вместо
него проверяется Origin (страница должна быть с того же адреса). Подключение идёт только к
серверу с подтверждённым отпечатком. Все открытия, закрытия и введённые команды пишутся в журнал
аудита; сессию закрывают простой 10 минут, общий срок и отзыв прав.

Протокол. Браузер шлёт текстовые JSON: {"t": "i", "d": "ввод"} и {"t": "r", "c": столбцы,
"r": строки}. Сервер шлёт вывод оболочки бинарными кадрами и по окончании текстовый
{"t": "x", "reason": "..."} (idle_timeout, client_closed, process_exit, revoked, max_duration).
"""

import json
import logging
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coordinator import auth
from coordinator.api.deps import load_user
from coordinator.credentials import CredentialsError
from coordinator.db.models import AuditLog, Server
from coordinator.domain.auth import AuthUser, has_role
from coordinator.domain.enums import OperationResult, RoleName
from coordinator.services import servers as service
from coordinator.ssh import client
from coordinator.ssh.client import SshError
from coordinator.ssh.terminal import (
    ClientMessage,
    JournalEntry,
    TerminalSession,
    clean_for_journal,
)

logger = logging.getLogger("coordinator.terminal")

router = APIRouter(tags=["terminal"])

MAX_SESSIONS = 5
MAX_MESSAGE_CHARS = 64 * 1024
# коды закрытия WebSocket: 4401 нет входа, 4403 нет прав или чужой Origin, 4404 нет сервера
CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_NOT_FOUND = 4404
CLOSE_UNAVAILABLE = 1013


def origin_matches(websocket: WebSocket) -> bool:
    """Страница, открывшая WebSocket, должна быть с того же адреса (защита от чужих сайтов)."""
    origin = websocket.headers.get("origin")
    host = websocket.headers.get("host")
    if not origin or not host:
        return False
    return urlsplit(origin).netloc == host


async def authenticate(websocket: WebSocket) -> AuthUser | None:
    settings = websocket.app.state.settings
    token = websocket.cookies.get(auth.ACCESS_COOKIE)
    if settings.jwt_secret is None or token is None:
        return None
    try:
        claims = auth.read_token(settings, token)
    except auth.TokenError:
        return None
    async with websocket.app.state.session_factory() as session:
        return await load_user(session, claims.user_id, claims.csrf)


async def _audit(
    factory: async_sessionmaker[AsyncSession],
    user: AuthUser,
    server: Server,
    action: str,
    ip: str | None,
    details: dict[str, object],
    result: OperationResult = OperationResult.SUCCESS,
) -> None:
    try:
        async with factory() as session, session.begin():
            session.add(
                AuditLog(
                    user_id=user.id,
                    username=user.username,
                    action=action,
                    target_type="server",
                    target_id=str(server.id),
                    result=result,
                    ip=ip,
                    details={"server": server.name, **details},
                )
            )
    except Exception:
        logger.exception("terminal: cannot write the audit record")


def _parse(raw: str) -> ClientMessage | None:
    if len(raw) > MAX_MESSAGE_CHARS:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("t") == "i" and isinstance(data.get("d"), str):
        return ClientMessage("input", data["d"])
    if data.get("t") == "r" and isinstance(data.get("c"), int) and isinstance(data.get("r"), int):
        return ClientMessage("resize", cols=data["c"], rows=data["r"])
    return None


def _size(websocket: WebSocket) -> tuple[int, int]:
    def number(name: str, default: int, low: int, high: int) -> int:
        raw = websocket.query_params.get(name, "")
        return int(raw) if raw.isdigit() and low <= int(raw) <= high else default

    return number("cols", 80, 20, 500), number("rows", 24, 5, 200)


@router.websocket("/api/servers/{server_id}/terminal")
async def terminal(websocket: WebSocket, server_id: int) -> None:
    app = websocket.app
    factory = app.state.session_factory
    if not origin_matches(websocket):
        await websocket.close(code=CLOSE_FORBIDDEN)
        return
    user = await authenticate(websocket)
    if user is None:
        await websocket.close(code=CLOSE_UNAUTHORIZED)
        return
    if not has_role(user.roles, RoleName.ADMIN):
        await websocket.close(code=CLOSE_FORBIDDEN)
        return
    ip = websocket.client.host if websocket.client else None

    async with factory() as session:
        server = await session.get(Server, server_id)
    if server is None:
        await websocket.close(code=CLOSE_NOT_FOUND)
        return

    await websocket.accept()

    async def refuse(reason: str) -> None:
        await websocket.send_text(json.dumps({"t": "x", "reason": reason}))
        await websocket.close(code=1000)

    if server.host_key is None or server.host_key_confirmed_at is None:
        await refuse("host_key_unconfirmed")
        return
    if getattr(app.state, "terminal_sessions", 0) >= MAX_SESSIONS:
        await refuse("too_many_sessions")
        return
    try:
        box = service.credentials_box(app.state.settings)
        target = service.target_of(server, box)
    except (service.ServerFlowError, CredentialsError):
        await refuse("credentials_unavailable")
        return

    app.state.terminal_sessions = getattr(app.state, "terminal_sessions", 0) + 1
    started = time.monotonic()
    reason = "error"
    opened = False
    try:
        try:
            conn = await client.connect(target, server.host_key)
        except SshError as exc:
            await _audit(
                factory,
                user,
                server,
                "terminal.open",
                ip,
                {"error": exc.code},
                OperationResult.FAILURE,
            )
            await refuse(exc.code)
            return
        async with conn:
            cols, rows = _size(websocket)
            process = await conn.create_process(
                term_type="xterm-256color", term_size=(cols, rows), encoding=None
            )
            opened = True
            await _audit(factory, user, server, "terminal.open", ip, {"cols": cols, "rows": rows})

            async def journal(entry: JournalEntry) -> None:
                await _audit(
                    factory,
                    user,
                    server,
                    "terminal.blocked" if entry.kind == "blocked" else "terminal.command",
                    ip,
                    {
                        "line": clean_for_journal(entry),
                        "edited": entry.edited,
                        "reason": entry.reason,
                    },
                    OperationResult.DENIED if entry.kind == "blocked" else OperationResult.SUCCESS,
                )

            async def still_allowed() -> bool:
                async with factory() as session:
                    current = await load_user(session, user.id, user.csrf)
                return current is not None and has_role(current.roles, RoleName.ADMIN)

            async def receive() -> ClientMessage | None:
                while True:
                    event = await websocket.receive()
                    if event["type"] == "websocket.disconnect":
                        return None
                    raw = event.get("text")
                    if raw is None:
                        continue  # бинарные кадры от браузера не ждём
                    message = _parse(raw)
                    if message is not None:
                        return message

            session_ = TerminalSession(
                process,
                send_output=websocket.send_bytes,
                journal=journal,
                still_allowed=still_allowed,
            )
            reason = await session_.run(receive)
    finally:
        app.state.terminal_sessions -= 1
        if opened:
            seconds = round(time.monotonic() - started)
            await _audit(
                factory, user, server, "terminal.close", ip, {"reason": reason, "seconds": seconds}
            )
            try:
                await websocket.send_text(json.dumps({"t": "x", "reason": reason}))
                await websocket.close(code=1000)
            except Exception:  # браузер уже ушёл: закрывать нечего
                logger.debug("terminal: the socket was already closed")
