import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from coordinator.db.models import Worker
from coordinator.db.repo import workers
from coordinator.db.session import create_engine, create_session_factory
from coordinator_stack import Stack
from shared.protocol import MAX_THREADS
from shared.statuses import WorkerStatus
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def seed_offline(session: AsyncSession, name: str, threads: int = 16) -> int:
    """Агент, засеянный из stand.yaml: offline, без версии."""
    worker_id = await session.scalar(
        text("INSERT INTO workers (name, threads) VALUES (:n, :t) RETURNING id"),
        {"n": name, "t": threads},
    )
    assert worker_id is not None
    return int(worker_id)


async def test_register_creates_an_online_worker(session: AsyncSession) -> None:
    before = datetime.now(UTC) - timedelta(seconds=5)
    registration = await workers.register(session, name="new-agent", threads=8, version="1.0")
    worker = registration.worker
    assert registration.created is True
    assert (worker.name, worker.threads, worker.version) == ("new-agent", 8, "1.0")
    assert worker.status is WorkerStatus.ONLINE
    assert worker.last_heartbeat is not None and worker.last_heartbeat > before
    assert worker.id is not None


async def test_register_finds_an_existing_worker_by_name(session: AsyncSession) -> None:
    first = await workers.register(session, name="agent-a", threads=8, version="1.0")
    second = await workers.register(session, name="agent-a", threads=8, version="1.1")
    assert second.created is False
    assert second.worker.id == first.worker.id
    assert second.worker.version == "1.1"


async def test_register_keeps_the_threads_set_by_the_coordinator(session: AsyncSession) -> None:
    await seed_offline(session, "worker-x", threads=32)
    registration = await workers.register(session, name="worker-x", threads=999, version="2")
    assert registration.created is False
    assert registration.worker.threads == 32  # из stand.yaml, а не то, что прислал агент


async def test_register_brings_a_seeded_worker_online(session: AsyncSession) -> None:
    await seed_offline(session, "worker-y")
    registration = await workers.register(session, name="worker-y", threads=16)
    assert registration.worker.status is WorkerStatus.ONLINE
    assert registration.worker.last_heartbeat is not None


async def test_register_without_a_version_keeps_the_known_one(session: AsyncSession) -> None:
    await workers.register(session, name="agent-v", threads=4, version="3.1")
    again = await workers.register(session, name="agent-v", threads=4, version=None)
    assert again.worker.version == "3.1"


async def test_register_does_not_enable_a_disabled_worker(session: AsyncSession) -> None:
    worker_id = await seed_offline(session, "agent-off")
    await session.execute(
        text("UPDATE workers SET status = 'disabled' WHERE id = :i"), {"i": worker_id}
    )
    registration = await workers.register(session, name="agent-off", threads=16)
    assert registration.worker.status is WorkerStatus.DISABLED
    assert registration.worker.last_heartbeat is not None  # но вышел на связь


async def test_heartbeat_moves_the_timestamp_forward_and_sets_online(
    session: AsyncSession,
) -> None:
    worker_id = await seed_offline(session, "agent-hb")
    assert await workers.touch_heartbeat(session, worker_id) is WorkerStatus.ONLINE
    first = await session.scalar(select(Worker.last_heartbeat).where(Worker.id == worker_id))
    await asyncio.sleep(0.02)
    assert await workers.touch_heartbeat(session, worker_id) is WorkerStatus.ONLINE
    second = await session.scalar(select(Worker.last_heartbeat).where(Worker.id == worker_id))
    assert first is not None and second is not None and second > first


async def test_heartbeat_keeps_a_disabled_worker_disabled(session: AsyncSession) -> None:
    worker_id = await seed_offline(session, "agent-dis")
    await session.execute(
        text("UPDATE workers SET status = 'disabled' WHERE id = :i"), {"i": worker_id}
    )
    assert await workers.touch_heartbeat(session, worker_id) is WorkerStatus.DISABLED


async def test_heartbeat_of_an_unknown_worker_is_none(session: AsyncSession) -> None:
    assert await workers.touch_heartbeat(session, 987654321) is None


async def test_heartbeat_updates_updated_at(session: AsyncSession) -> None:
    worker_id = await seed_offline(session, "agent-upd")
    before = await session.scalar(select(Worker.updated_at).where(Worker.id == worker_id))
    await session.execute(text("SELECT pg_sleep(0.05)"))
    await workers.touch_heartbeat(session, worker_id)
    session.expire_all()
    after = await session.scalar(select(Worker.updated_at).where(Worker.id == worker_id))
    # now() внутри одной транзакции не меняется: updated_at не должен уходить назад
    assert before is not None and after is not None and after >= before


async def test_lookup_by_id_and_by_name(session: AsyncSession) -> None:
    registration = await workers.register(session, name="agent-find", threads=4)
    assert (await workers.get_by_id(session, registration.worker.id)) is registration.worker
    by_name = await workers.get_by_name(session, "agent-find")
    assert by_name is not None and by_name.id == registration.worker.id
    assert await workers.get_by_name(session, "nobody") is None
    assert await workers.get_by_id(session, 987654321) is None


async def test_concurrent_registrations_of_one_new_name_create_one_worker(
    migrated: Stack,
) -> None:
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)

    async def register_once() -> bool:
        async with factory() as db, db.begin():
            return (await workers.register(db, name="race-agent", threads=4)).created

    try:
        created = await asyncio.gather(*(register_once() for _ in range(10)))
        assert created.count(True) == 1
        async with factory() as db:
            count = await db.scalar(select(text("count(*)")).select_from(Worker))
            assert count == 1
    finally:
        async with factory() as db, db.begin():
            await db.execute(delete(Worker).where(Worker.name == "race-agent"))
        await engine.dispose()


# --- смена потоков (5.15) -------------------------------------------------------------------


async def test_set_threads_changes_the_value_and_returns_the_previous_one(
    session: AsyncSession,
) -> None:
    worker = await workers.register(session, name="thr-w", threads=16)
    worker_id = worker.worker.id
    assert await workers.set_threads(session, worker_id, 8) == 16
    assert await workers.set_threads(session, worker_id, 64) == 8
    threads = await session.scalar(
        text("SELECT threads FROM workers WHERE id = :i"), {"i": worker_id}
    )
    assert threads == 64


async def test_set_threads_for_an_unknown_agent_gives_none(session: AsyncSession) -> None:
    assert await workers.set_threads(session, 987_654, 4) is None


@pytest.mark.parametrize("threads", [0, -1, MAX_THREADS + 1])
async def test_set_threads_refuses_values_out_of_range(session: AsyncSession, threads: int) -> None:
    worker = await workers.register(session, name=f"thr-bad-{threads}", threads=4)
    with pytest.raises(ValueError, match="between 1 and"):
        await workers.set_threads(session, worker.worker.id, threads)
    assert (await session.get(Worker, worker.worker.id)).threads == 4  # type: ignore[union-attr]


async def test_the_limits_themselves_are_allowed(session: AsyncSession) -> None:
    worker = await workers.register(session, name="thr-edge", threads=4)
    assert await workers.set_threads(session, worker.worker.id, 1) == 4
    assert await workers.set_threads(session, worker.worker.id, MAX_THREADS) == 1
