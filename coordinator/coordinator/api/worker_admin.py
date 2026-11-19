"""API агентов для фронта: список и управление (6.12). Агентские запросы лежат в workers.py."""

from fastapi import APIRouter, Request, status
from sqlalchemy import select

from coordinator.api.deps import RequireAdmin, RequireOperator, RequireViewer, SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.schemas import RotateTokenOut, WorkerOut, WorkerPatchRequest
from coordinator.config import Settings
from coordinator.db.models import Worker
from coordinator.db.repo import events, workers
from coordinator.domain.enums import OperationResult
from coordinator.security import issue_token
from coordinator.services import live
from coordinator.services import workers as workers_service

router = APIRouter(prefix="/api/workers", tags=["workers"])


async def _out(request: Request, worker: Worker) -> WorkerOut:
    snapshot = None
    try:
        snapshot = await live.load_worker_snapshot(request.app.state.redis, worker.id)
    except Exception:  # недоступный Redis не должен ломать список: живые данные потерять можно
        snapshot = None
    return WorkerOut(
        id=worker.id,
        name=worker.name,
        version=worker.version,
        status=worker.status,
        last_heartbeat=worker.last_heartbeat,
        threads=worker.threads,
        disk_free=worker.disk_free,
        live=snapshot,
    )


@router.get("", dependencies=[RequireViewer], response_model=list[WorkerOut])
async def list_workers(request: Request, session: SessionDep) -> list[WorkerOut]:
    """Все агенты со статусом, потоками и снимком ресурсов из последнего heartbeat."""
    rows = (await session.scalars(select(Worker).order_by(Worker.name))).all()
    return [await _out(request, w) for w in rows]


@router.patch("/{worker_id}", dependencies=[RequireOperator], response_model=WorkerOut)
async def patch_worker(
    worker_id: int, body: WorkerPatchRequest, request: Request, session: SessionDep
) -> WorkerOut:
    """Меняет потоки агента и отключает или возвращает его. Агент узнаёт из heartbeat."""
    try:
        worker = await workers_service.update_worker(
            session, worker_id, threads=body.threads, enabled=body.enabled
        )
    except workers_service.WorkerNotFoundError as exc:
        raise ApiError(404, "worker_not_found", str(exc)) from exc
    except workers_service.WorkerValidationError as exc:
        raise ApiError(422, "invalid_worker", str(exc)) from exc
    return await _out(request, worker)


@router.delete("/{worker_id}", dependencies=[RequireAdmin], status_code=status.HTTP_204_NO_CONTENT)
async def delete_worker(worker_id: int, session: SessionDep) -> None:
    """Удаляет запись агента (только admin). Работающего (online) агента удалить нельзя: сначала
    остановите службу на его сервере или отключите его. Видео и результаты остаются."""
    try:
        await workers_service.delete_worker(session, worker_id)
    except workers_service.WorkerNotFoundError as exc:
        raise ApiError(404, "worker_not_found", str(exc)) from exc
    except workers_service.WorkerConflictError as exc:
        raise ApiError(409, "worker_online", str(exc)) from exc


@router.post(
    "/{worker_id}/rotate-token", dependencies=[RequireAdmin], response_model=RotateTokenOut
)
async def rotate_token(worker_id: int, request: Request, session: SessionDep) -> RotateTokenOut:
    """Ротация токена агента: новый токен доходит до агента в ответе на heartbeat.

    Прежний токен действует ещё `token_rotation_grace_s` секунд. Сам токен в ответе не
    показывается никому: он лежит в Redis, пока агент его не заберёт. Если агент не успел
    (Redis потерял токен), он перерегистрируется по ключу регистрации.
    """
    settings: Settings = request.app.state.settings
    if await session.get(Worker, worker_id) is None:
        raise ApiError(404, "worker_not_found", f"worker {worker_id} not found")
    token, token_hash = issue_token(worker_id)
    try:
        await live.stash_new_token(request.app.state.redis, worker_id, token)
    except Exception as exc:
        raise ApiError(503, "redis_unavailable", "cannot hand over a new token now") from exc
    await workers.rotate_token_hash(
        session, worker_id, token_hash, grace_s=settings.token_rotation_grace_s
    )
    await events.record(
        session,
        operation="worker.token_rotated",
        result=OperationResult.SUCCESS,
        worker_id=worker_id,
    )
    return RotateTokenOut(grace_s=settings.token_rotation_grace_s)
