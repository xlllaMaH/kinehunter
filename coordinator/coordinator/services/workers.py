"""Управление агентами оператором: потоки и отключение (6.12).

Сервис работает в транзакции вызывающего кода. Статус агента меняется только по таблице WORKER.
"""

from shared.protocol import MAX_THREADS
from shared.statuses import ChunkStatus, WorkerStatus
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import RangeChunk, Worker
from coordinator.db.repo import events, workers
from coordinator.domain.enums import OperationResult
from coordinator.domain.states import WORKER


class WorkerNotFoundError(LookupError):
    def __init__(self, worker_id: int) -> None:
        super().__init__(f"worker {worker_id} not found")
        self.worker_id = worker_id


class WorkerValidationError(ValueError):
    """Параметры агента неверны: сообщение можно показать пользователю."""


async def update_worker(
    session: AsyncSession,
    worker_id: int,
    *,
    threads: int | None = None,
    enabled: bool | None = None,
    user_id: int | None = None,
) -> Worker:
    """Меняет потоки агента и/или отключает и включает его.

    Новые потоки доходят до агента в ответе на ближайший heartbeat. Отключённый (`disabled`)
    агент блоков не получает и по команде pause стоит; включённый возвращается в offline и
    становится online первым же heartbeat.
    """
    worker = await session.scalar(
        select(Worker)
        .where(Worker.id == worker_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if worker is None:
        raise WorkerNotFoundError(worker_id)
    changes: dict[str, object] = {}
    if threads is not None:
        if not 1 <= threads <= MAX_THREADS:
            raise WorkerValidationError(f"threads must be between 1 and {MAX_THREADS}")
        previous = await workers.set_threads(session, worker_id, threads)
        changes["threads"] = {"from": previous, "to": threads}
    if enabled is not None:
        target = WorkerStatus.OFFLINE if enabled else WorkerStatus.DISABLED
        is_disabled = worker.status is WorkerStatus.DISABLED
        if enabled == (not is_disabled):
            pass  # уже в нужном состоянии: повтор запроса ничего не меняет
        else:
            WORKER.ensure(worker.status, target)
            worker.status = target
            changes["enabled"] = enabled
    if changes:
        await session.flush()
        await events.record(
            session,
            operation="worker.updated",
            result=OperationResult.SUCCESS,
            worker_id=worker_id,
            details={**changes, "user_id": user_id},
        )
    await session.refresh(worker)
    return worker


class WorkerConflictError(Exception):
    """Агента сейчас нельзя удалить: сообщение можно показать пользователю."""


async def delete_worker(
    session: AsyncSession, worker_id: int, *, user_id: int | None = None
) -> str:
    """Удаляет запись агента (только admin). Возвращает имя удалённого агента.

    Работающего (online) агента удалить нельзя: он тут же зарегистрировался бы заново. Сначала
    остановите службу на его сервере или отключите его (`disabled`). Блоки, которые агент ещё
    держит, возвращаются в очередь. Видео, результаты и задания остаются: от агента в них
    пропадает только ссылка (в базе стоит ON DELETE SET NULL или CASCADE для его же снимков).
    Если служба на сервере ещё жива, она зарегистрируется снова (имя свободно).
    """
    worker = await session.scalar(
        select(Worker)
        .where(Worker.id == worker_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if worker is None:
        raise WorkerNotFoundError(worker_id)
    if worker.status is WorkerStatus.ONLINE:
        raise WorkerConflictError(
            f"agent {worker.name} is online: stop its service on the server or disable it first"
        )
    name = worker.name
    released = (
        await session.execute(
            update(RangeChunk)
            .where(RangeChunk.leased_by == worker_id, RangeChunk.status == ChunkStatus.LEASED)
            .values(status=ChunkStatus.PENDING, leased_by=None, lease_expires_at=None)
            .execution_options(synchronize_session=False)
        )
    ).rowcount
    await events.record(
        session,
        operation="worker.deleted",
        result=OperationResult.SUCCESS,
        details={"name": name, "released_chunks": released, "user_id": user_id},
    )
    await session.delete(worker)
    await session.flush()
    return name
