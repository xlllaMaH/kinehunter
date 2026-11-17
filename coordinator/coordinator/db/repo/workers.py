"""Агенты: регистрация по имени и отметка heartbeat. Коммитит вызывающий код, не репозиторий."""

from dataclasses import dataclass
from datetime import timedelta

from shared.protocol import MAX_THREADS
from shared.statuses import WorkerStatus
from sqlalchemy import case, func, literal, literal_column, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.db.models import Worker

_COLUMNS = Worker.__table__.c


@dataclass(frozen=True)
class Registration:
    worker: Worker
    created: bool  # False: агент уже был в базе (засеян из stand.yaml или регистрировался раньше)


def _online_unless_disabled():
    """Отключённый оператором агент онлайн не становится, остальные становятся online."""
    return case(
        (_COLUMNS.status == WorkerStatus.DISABLED, literal(WorkerStatus.DISABLED.value)),
        else_=literal(WorkerStatus.ONLINE.value),
    )


async def get_by_id(session: AsyncSession, worker_id: int) -> Worker | None:
    return await session.get(Worker, worker_id)


async def get_by_name(session: AsyncSession, name: str) -> Worker | None:
    return await session.scalar(select(Worker).where(Worker.name == name))


async def register(
    session: AsyncSession, *, name: str, threads: int, version: str | None = None
) -> Registration:
    """Находит агента по имени или создаёт его; одним запросом, поэтому безопасно при гонке.

    Для существующего агента число потоков не меняется: его задаёт координатор (stand.yaml и
    ответ на heartbeat), а не агент. Версия обновляется, если агент её прислал.
    """
    stmt = insert(Worker).values(
        name=name,
        threads=threads,
        version=version,
        status=WorkerStatus.ONLINE,
        last_heartbeat=func.clock_timestamp(),
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["name"],
        set_={
            "version": func.coalesce(stmt.excluded.version, _COLUMNS.version),
            "status": _online_unless_disabled(),
            "last_heartbeat": func.clock_timestamp(),
        },
    ).returning(Worker, literal_column("(xmax = 0)").label("created"))
    row = (await session.execute(stmt, execution_options={"populate_existing": True})).one()
    return Registration(worker=row.Worker, created=row.created)


async def touch_heartbeat(
    session: AsyncSession, worker_id: int, *, disk_free: int | None = None
) -> WorkerStatus | None:
    """Отмечает heartbeat и свободное место агента, если он его прислал.

    Возвращает статус агента или None, если такого агента нет.
    """
    values: dict[str, object] = {
        "last_heartbeat": func.clock_timestamp(),
        "status": _online_unless_disabled(),
    }
    if disk_free is not None:
        values["disk_free"] = disk_free
    result = await session.execute(
        update(Worker)
        .where(Worker.id == worker_id)
        .values(**values)
        .returning(Worker.status)
        .execution_options(synchronize_session=False)
    )
    return result.scalar_one_or_none()


async def set_threads(session: AsyncSession, worker_id: int, threads: int) -> int | None:
    """Меняет число потоков агента. Возвращает прежнее число или None, если агента нет.

    Агент узнаёт новое значение из ответа на ближайший heartbeat, а доли общего лимита запросов
    пересчитываются сразу: они считаются по потокам при каждом heartbeat.
    """
    if not 1 <= threads <= MAX_THREADS:
        raise ValueError(f"threads must be between 1 and {MAX_THREADS}")
    previous = await session.scalar(select(Worker.threads).where(Worker.id == worker_id))
    if previous is None:
        return None
    await session.execute(
        update(Worker)
        .where(Worker.id == worker_id)
        .values(threads=threads)
        .execution_options(synchronize_session=False)
    )
    return int(previous)


async def set_token_hash(session: AsyncSession, worker_id: int, token_hash: str) -> None:
    """Сохраняет хеш нового токена агента; прежний токен перестаёт подходить сразу."""
    await session.execute(
        update(Worker)
        .where(Worker.id == worker_id)
        .values(token_hash=token_hash, prev_token_hash=None, prev_token_expires_at=None)
        .execution_options(synchronize_session=False)
    )


async def rotate_token_hash(
    session: AsyncSession, worker_id: int, new_hash: str, *, grace_s: float
) -> bool:
    """Ротация: новый хеш становится основным, прежний живёт ещё `grace_s` секунд.

    Возвращает False, если агента нет.
    """
    result = await session.execute(
        update(Worker)
        .where(Worker.id == worker_id)
        .values(
            prev_token_hash=Worker.token_hash,
            prev_token_expires_at=func.clock_timestamp() + timedelta(seconds=grace_s),
            token_hash=new_hash,
        )
        .returning(Worker.id)
        .execution_options(synchronize_session=False)
    )
    return result.first() is not None


async def finish_rotation(session: AsyncSession, worker_id: int) -> None:
    """Агент перешёл на новый токен: прежний забывается раньше срока."""
    await session.execute(
        update(Worker)
        .where(Worker.id == worker_id)
        .values(prev_token_hash=None, prev_token_expires_at=None)
        .execution_options(synchronize_session=False)
    )


async def online_threads(session: AsyncSession) -> dict[int, int]:
    """Потоки агентов online: id → threads. По ним делится общий лимит запросов."""
    rows = await session.execute(
        select(Worker.id, Worker.threads).where(Worker.status == WorkerStatus.ONLINE)
    )
    return {worker_id: threads for worker_id, threads in rows}


async def mark_silent_offline(
    session: AsyncSession, *, silent_for_s: float
) -> list[tuple[int, str]]:
    """Агентов online, которые не присылали heartbeat дольше `silent_for_s`, делает offline.

    Возвращает (id, имя) тех, кого перевели. Отключённых оператором (disabled) и тех, кто ещё ни
    разу не присылал heartbeat, не трогает. Живой агент вернётся в online следующим heartbeat.
    """
    rows = await session.execute(
        update(Worker)
        .where(
            Worker.status == WorkerStatus.ONLINE,
            Worker.last_heartbeat < func.clock_timestamp() - timedelta(seconds=silent_for_s),
        )
        .values(status=WorkerStatus.OFFLINE)
        .returning(Worker.id, Worker.name)
        .execution_options(synchronize_session=False)
    )
    return [(r.id, r.name) for r in rows]
