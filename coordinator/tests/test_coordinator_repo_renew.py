import asyncio
from datetime import UTC, datetime

import pytest
from coordinator.db.repo import chunks
from coordinator.db.repo.chunks import NextIdOutOfRangeError
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.chunking import ChunkSpec
from coordinator_stack import Stack
from shared.statuses import ChunkStatus
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def make_job(session: AsyncSession) -> int:
    job_id = await session.scalar(
        text("INSERT INTO jobs (name, range_start, status) VALUES ('j', 0, 'running') RETURNING id")
    )
    assert job_id is not None
    return int(job_id)


async def make_worker(session: AsyncSession, name: str) -> int:
    worker_id = await session.scalar(
        text("INSERT INTO workers (name, threads) VALUES (:n, 4) RETURNING id"), {"n": name}
    )
    assert worker_id is not None
    return int(worker_id)


async def leased_chunk(session: AsyncSession, worker_id: int, job_id: int, start: int = 0) -> int:
    await chunks.create_many(session, job_id, [ChunkSpec(start, start + 999)])
    chunk = await chunks.lease(session, worker_id=worker_id)
    assert chunk is not None and chunk.start == start
    return chunk.id


async def set_expiry(session: AsyncSession, chunk_id: int, seconds: int) -> None:
    await session.execute(
        text(
            "UPDATE range_chunks "
            "SET lease_expires_at = clock_timestamp() + :s * interval '1 second' WHERE id = :i"
        ),
        {"s": seconds, "i": chunk_id},
    )


async def row(session: AsyncSession, chunk_id: int) -> dict[str, object]:
    result = await session.execute(
        text(
            "SELECT status, leased_by, next_id, attempt, lease_expires_at "
            "FROM range_chunks WHERE id = :i"
        ),
        {"i": chunk_id},
    )
    return dict(result.one()._mapping)


async def test_the_owner_extends_the_lease_and_saves_progress(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    chunk_id = await leased_chunk(session, worker, job)
    await set_expiry(session, chunk_id, 5)  # аренда почти кончилась
    chunk = await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=250)
    assert chunk is not None
    assert chunk.next_id == 250
    assert chunk.status is ChunkStatus.LEASED and chunk.leased_by == worker
    assert chunk.attempt == 1  # продление не новая попытка
    assert chunk.lease_expires_at is not None
    assert (chunk.lease_expires_at - datetime.now(UTC)).total_seconds() > 20


async def test_renewing_without_next_id_only_extends(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    chunk_id = await leased_chunk(session, worker, job)
    await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=100)
    chunk = await chunks.renew(session, chunk_id=chunk_id, worker_id=worker)
    assert chunk is not None and chunk.next_id == 100


async def test_someone_elses_chunk_is_refused_and_left_alone(session: AsyncSession) -> None:
    job = await make_job(session)
    owner, other = await make_worker(session, "owner"), await make_worker(session, "other")
    chunk_id = await leased_chunk(session, owner, job)
    before = await row(session, chunk_id)
    assert await chunks.renew(session, chunk_id=chunk_id, worker_id=other, next_id=500) is None
    assert await row(session, chunk_id) == before


@pytest.mark.parametrize("status", ["pending", "done", "failed"])
async def test_a_chunk_that_is_not_leased_is_refused(session: AsyncSession, status: str) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    chunk_id = await leased_chunk(session, worker, job)
    await session.execute(
        text(
            "UPDATE range_chunks SET status = :s, leased_by = NULL, lease_expires_at = NULL "
            "WHERE id = :i"
        ),
        {"s": status, "i": chunk_id},
    )
    assert await chunks.renew(session, chunk_id=chunk_id, worker_id=worker) is None


async def test_an_unknown_chunk_is_refused(session: AsyncSession) -> None:
    worker = await make_worker(session, "a")
    assert await chunks.renew(session, chunk_id=987654321, worker_id=worker) is None


async def test_an_expired_lease_nobody_took_can_still_be_renewed(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    chunk_id = await leased_chunk(session, worker, job)
    await set_expiry(session, chunk_id, -31)  # агент пришёл с progress через 31 секунду
    chunk = await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=300)
    assert chunk is not None and chunk.next_id == 300
    assert chunk.lease_expires_at is not None and chunk.lease_expires_at > datetime.now(UTC)


async def test_after_a_takeover_the_old_owner_is_refused(session: AsyncSession) -> None:
    job = await make_job(session)
    old, new = await make_worker(session, "old"), await make_worker(session, "new")
    chunk_id = await leased_chunk(session, old, job)
    await set_expiry(session, chunk_id, -31)
    taken = await chunks.lease(session, worker_id=new)
    assert taken is not None and taken.id == chunk_id
    assert await chunks.renew(session, chunk_id=chunk_id, worker_id=old, next_id=900) is None
    state = await row(session, chunk_id)
    assert (state["leased_by"], state["next_id"], state["attempt"]) == (new, 0, 2)


async def test_next_id_never_moves_backwards(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    chunk_id = await leased_chunk(session, worker, job)
    await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=600)
    # запоздавший повтор старого progress
    late = await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=200)
    assert late is not None and late.next_id == 600
    same = await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=600)
    assert same is not None and same.next_id == 600


async def test_next_id_may_reach_end_plus_one_but_not_beyond(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    chunk_id = await leased_chunk(session, worker, job, start=1000)  # блок [1000,1999]
    for bad in (999, 2001, 10**9):
        with pytest.raises(NextIdOutOfRangeError):
            await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=bad)
    full = await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, next_id=2000)
    assert full is not None and full.next_id == 2000
    assert (await row(session, chunk_id))["next_id"] == 2000


async def test_a_shorter_lease_never_shortens_the_current_one(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    chunk_id = await leased_chunk(session, worker, job)
    await set_expiry(session, chunk_id, 600)
    chunk = await chunks.renew(session, chunk_id=chunk_id, worker_id=worker, lease_seconds=5)
    assert chunk is not None and chunk.lease_expires_at is not None
    assert (chunk.lease_expires_at - datetime.now(UTC)).total_seconds() > 500


async def test_lease_duration_must_be_positive(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="positive"):
        await chunks.renew(session, chunk_id=1, worker_id=1, lease_seconds=0)
    with pytest.raises(ValueError, match="positive"):
        await chunks.extend_all(session, worker_id=1, lease_seconds=-1)


async def test_heartbeat_extends_every_leased_chunk_of_the_worker(session: AsyncSession) -> None:
    job = await make_job(session)
    mine, other = await make_worker(session, "mine"), await make_worker(session, "other")
    first = await leased_chunk(session, mine, job, start=0)
    await chunks.create_many(session, job, [ChunkSpec(1000, 1999)])
    second = int(
        await session.scalar(
            text(
                "UPDATE range_chunks SET status = 'leased', leased_by = :w, "
                "lease_expires_at = clock_timestamp() + interval '3 seconds' "
                "WHERE job_id = :j AND start = 1000 RETURNING id"
            ),
            {"w": mine, "j": job},
        )  # type: ignore[arg-type]
    )  # второй блок того же агента: lease теперь возвращает ему только один
    foreign = await leased_chunk(session, other, job, start=2000)
    for chunk_id in (first, second, foreign):
        await set_expiry(session, chunk_id, 3)
    assert await chunks.extend_all(session, worker_id=mine) == 2
    for chunk_id in (first, second):
        expiry = (await row(session, chunk_id))["lease_expires_at"]
        assert isinstance(expiry, datetime) and (expiry - datetime.now(UTC)).total_seconds() > 20
    foreign_expiry = (await row(session, foreign))["lease_expires_at"]
    assert isinstance(foreign_expiry, datetime)
    assert (foreign_expiry - datetime.now(UTC)).total_seconds() < 10  # чужой блок не тронут


async def test_heartbeat_ignores_finished_chunks_and_idle_workers(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    idle = await make_worker(session, "idle")
    chunk_id = await leased_chunk(session, worker, job)
    assert await chunks.extend_all(session, worker_id=idle) == 0
    await session.execute(
        text("UPDATE range_chunks SET status = 'done' WHERE id = :i"), {"i": chunk_id}
    )
    assert await chunks.extend_all(session, worker_id=worker) == 0


async def test_heartbeat_keeps_an_expired_chunk_nobody_took(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "a")
    chunk_id = await leased_chunk(session, worker, job)
    await set_expiry(session, chunk_id, -10)
    assert await chunks.extend_all(session, worker_id=worker) == 1
    # блок не успели отнять, и после heartbeat другой агент его уже не возьмёт
    other = await make_worker(session, "b")
    assert await chunks.lease(session, worker_id=other) is None


async def test_renewal_and_takeover_race_has_exactly_one_winner(migrated: Stack) -> None:
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    try:
        for attempt in range(8):
            async with factory() as db, db.begin():
                job = await make_job(db)
                old = await make_worker(db, f"old-{attempt}")
                new = await make_worker(db, f"new-{attempt}")
                chunk_id = await leased_chunk(db, old, job)
                await set_expiry(db, chunk_id, -5)

            async def renew(chunk: int = chunk_id, worker: int = old) -> bool:
                async with factory() as db, db.begin():
                    return await chunks.renew(db, chunk_id=chunk, worker_id=worker) is not None

            async def take(worker: int = new) -> bool:
                async with factory() as db, db.begin():
                    return await chunks.lease(db, worker_id=worker) is not None

            renewed, taken = await asyncio.gather(renew(), take())
            assert renewed != taken, f"round {attempt}: renewed={renewed}, taken={taken}"
            async with factory() as db:
                owner = (await row(db, chunk_id))["leased_by"]
            assert owner == (old if renewed else new)
    finally:
        async with factory() as db, db.begin():
            await db.execute(text("DELETE FROM jobs WHERE name = 'j'"))
            await db.execute(text("DELETE FROM workers WHERE name ~ '^(old|new)-'"))
        await engine.dispose()
