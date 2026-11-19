"""Аудит действий пользователей (6.21): кто, что, над чем и чем кончилось.

В `audit_log` попадают все изменяющие запросы пользователей (создание и управление заданиями,
агентами, вход и выход), попытки без прав или без входа и выгрузки CSV. Запросы агентов сюда не
входят: они идут по токену агента и описаны в журнале событий. Тела запросов и ответов не пишутся:
в записи только действие, цель, результат и адрес.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request, Response

from coordinator.db.models import AuditLog
from coordinator.domain.auth import AuthUser
from coordinator.domain.enums import OperationResult

logger = logging.getLogger("coordinator.audit")

# (метод, шаблон пути) -> действие. Всё, чего тут нет и что меняет данные, пишется как
# "<метод> <шаблон>": новый эндпоинт не пропадёт из аудита, пока ему не придумали имя.
ACTIONS: dict[tuple[str, str], str] = {
    ("POST", "/api/auth/login"): "auth.login",
    ("POST", "/api/auth/logout"): "auth.logout",
    ("POST", "/api/jobs"): "job.create",
    ("PATCH", "/api/jobs/{job_id}"): "job.update",
    ("DELETE", "/api/jobs/{job_id}"): "job.delete",
    ("POST", "/api/jobs/{job_id}/start"): "job.start",
    ("POST", "/api/jobs/{job_id}/pause"): "job.pause",
    ("POST", "/api/jobs/{job_id}/resume"): "job.resume",
    ("POST", "/api/jobs/{job_id}/stop"): "job.stop",
    ("POST", "/api/jobs/{job_id}/items/retry"): "job.retry_failed",
    ("POST", "/api/jobs/{job_id}/workers/{worker_id}"): "job.worker_assign",
    ("DELETE", "/api/jobs/{job_id}/workers/{worker_id}"): "job.worker_unassign",
    ("GET", "/api/jobs/{job_id}/items"): "job.export",
    ("PATCH", "/api/workers/{worker_id}"): "worker.update",
    ("DELETE", "/api/workers/{worker_id}"): "worker.delete",
    ("POST", "/api/workers/{worker_id}/rotate-token"): "worker.rotate_token",
    ("POST", "/api/servers"): "server.create",
    ("PATCH", "/api/servers/{server_id}"): "server.update",
    ("DELETE", "/api/servers/{server_id}"): "server.delete",
    ("POST", "/api/servers/{server_id}/check"): "server.check",
    ("POST", "/api/servers/{server_id}/trust-host-key"): "server.trust_host_key",
    ("POST", "/api/servers/{server_id}/deploy"): "server.deploy",
    # просмотр видео (11.09): чтение, но с выдачей ссылки на файл, поэтому в аудите
    ("GET", "/api/media/{external_id}/play"): "media.play",
    ("DELETE", "/api/media/{external_id}"): "media.delete",
}

# Чтение, которое всё равно пишется в аудит (выдача файла или ссылки на него)
_AUDITED_READS = frozenset({("GET", "/api/media/{external_id}/play")})

# Маршруты агентов в аудит пользователей не входят
_AGENT_SUFFIXES = (
    "/register",
    "/heartbeat",
    "/lease",
    "/progress",
    "/complete",
    "/fail",
    "/downloads/queued",
    "/downloads/claim",
    "/downloads/done",
    "/uploads/done",
)
_CHANGING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Продление сессии идёт каждые несколько минут, пока человек работает: в аудите это был бы шум
_NOT_AUDITED = frozenset({("POST", "/api/auth/refresh")})


def route_template(request: Request) -> str | None:
    """Шаблон пути сработавшего маршрута (`/api/jobs/{job_id}`) или None, если маршрута не было.

    Известен только после обработки запроса: роутер кладёт найденный маршрут в `scope`.
    """
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return str(path) if path else None


def is_agent_call(method: str, template: str) -> bool:
    return (
        method == "POST"
        and template.startswith("/api/workers/")
        and template.endswith(_AGENT_SUFFIXES)
    )


def should_audit(request: Request, template: str) -> bool:
    if not template.startswith("/api/") or is_agent_call(request.method, template):
        return False
    if (request.method, template) in _NOT_AUDITED:
        return False
    if request.method in _CHANGING:
        return True
    # чтение не пишем, кроме выгрузки файла с результатами и выдачи ссылки на видео
    if (request.method, template) in _AUDITED_READS:
        return True
    return (request.method, template) in ACTIONS and request.query_params.get("format") == "csv"


def result_for(status_code: int) -> OperationResult:
    if status_code < 400:
        return OperationResult.SUCCESS
    if status_code in (401, 403, 429):
        return OperationResult.DENIED
    return OperationResult.FAILURE


def build_entry(request: Request, template: str, status_code: int) -> AuditLog:
    user: AuthUser | None = getattr(request.state, "audit_user", None)
    action = ACTIONS.get((request.method, template), f"{request.method.lower()} {template}")
    params = request.path_params
    target_type = target_id = None
    for key, kind in (
        ("job_id", "job"),
        ("worker_id", "worker"),
        ("server_id", "server"),
        ("external_id", "video"),
    ):
        if key in params:
            target_type, target_id = kind, str(params[key])
            break
    details: dict[str, Any] = {"status": status_code}
    if "job_id" in params and "worker_id" in params:
        details["worker_id"] = params["worker_id"]
    details.update(getattr(request.state, "audit_details", {}))
    return AuditLog(
        user_id=None if user is None else user.id,
        username=(None if user is None else user.username)
        or getattr(request.state, "audit_username", None),
        action=action,
        target_type=target_type,
        target_id=target_id,
        result=result_for(status_code),
        ip=request.client.host if request.client else None,
        details=details,
    )


async def audit_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Пишет запись аудита после ответа. Сбой записи не ломает ответ пользователю."""
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        template = route_template(request)
        if template is not None and should_audit(request, template):
            try:
                async with request.app.state.session_factory() as session, session.begin():
                    session.add(build_entry(request, template, status_code))
            except Exception:
                logger.exception("audit: cannot write the record")
