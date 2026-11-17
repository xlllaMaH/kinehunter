"""API агентов для фронта: список и управление (6.12). Агентские запросы лежат в workers.py."""

from fastapi import APIRouter, Request
from sqlalchemy import select

from coordinator.api.deps import SessionDep
from coordinator.api.errors import ApiError
from coordinator.api.schemas import WorkerOut, WorkerPatchRequest
from coordinator.db.models import Worker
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


@router.get("", response_model=list[WorkerOut])
async def list_workers(request: Request, session: SessionDep) -> list[WorkerOut]:
    """Все агенты со статусом, потоками и снимком ресурсов из последнего heartbeat."""
    rows = (await session.scalars(select(Worker).order_by(Worker.name))).all()
    return [await _out(request, w) for w in rows]


@router.patch("/{worker_id}", response_model=WorkerOut)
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
