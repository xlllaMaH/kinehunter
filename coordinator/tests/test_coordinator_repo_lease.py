import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from coordinator.db.models import RangeChunk
from coordinator.db.repo import chunks
from coordinator.db.repo.chunks import DEFAULT_LEASE_SECONDS, WorkerNotFoundError
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.chunking import ChunkSpec
from coordinator_stack import Stack
from shared.statuses import ChunkStatus
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def make_job(session: AsyncSession, status: str = "running", end: int | None = None) -> int:
    job_id = await session.scalar(
        text(
            "INSERT INTO jobs (name, range_start, range_end, status) "
            "VALUES ('j', 0, :e, :s) RETURNING id"
        ),
        {"e": end, "s": status},
    )
    assert job_id is not None
    return int(job_id)


async def make_worker(session: AsyncSession, name: str, status: str = "online") -> int:
    worker_id = await session.scalar(
        text("INSERT INTO workers (name, threads, status) VALUES (:n, 4, :s) RETURNING id"),
        {"n": name, "s": status},
    )
    assert worker_id is not None
    return int(worker_id)


async def add_chunks(session: AsyncSession, job_id: int, *starts: int, size: int = 1000) -> None:
    await chunks.create_many(session, job_id, [ChunkSpec(s, s + size - 1) for s in starts])


async def expire(session: AsyncSession, chunk_id: int) -> None:
    await session.execute(
        text(
            "UPDATE range_chunks SET lease_expires_at = clock_timestamp() - interval '1 second' "
            "WHERE id = :i"
        ),
        {"i": chunk_id},
    )


async def test_nothing_to_lease_gives_none(session: AsyncSession) -> None:
    worker = await make_worker(session, "w")
    assert await chunks.lease(session, worker_id=worker) is None


async def test_lease_takes_the_lowest_start_and_fills_the_lease_fields(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await add_chunks(session, job, 2000, 0, 1000)
    before = datetime.now(UTC)
    chunk = await chunks.lease(session, worker_id=worker)
    assert chunk is not None
    assert (chunk.start, chunk.end, chunk.next_id) == (0, 999, 0)
    assert chunk.status is ChunkStatus.LEASED
    assert chunk.leased_by == worker
    assert chunk.attempt == 1
    assert chunk.lease_expires_at is not None
    expected = before + timedelta(seconds=DEFAULT_LEASE_SECONDS)
    assert abs((chunk.lease_expires_at - expected).total_seconds()) < 5


async def test_default_lease_is_thirty_seconds() -> None:
    assert DEFAULT_LEASE_SECONDS == 30


async def test_custom_lease_duration(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await add_chunks(session, job, 0)
    chunk = await chunks.lease(session, worker_id=worker, lease_seconds=120)
    assert chunk is not None and chunk.lease_expires_at is not None
    remaining = (chunk.lease_expires_at - datetime.now(UTC)).total_seconds()
    assert 100 < remaining < 125  # часы базы и Python расходятся на миллисекунды


@pytest.mark.parametrize("seconds", [0, -5])
async def test_lease_duration_must_be_positive(session: AsyncSession, seconds: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        await chunks.lease(session, worker_id=1, lease_seconds=seconds)


async def test_leases_go_in_order_as_the_worker_finishes_its_blocks(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await add_chunks(session, job, 0, 1000, 2000)
    starts = []
    for _ in range(3):
        chunk = await chunks.lease(session, worker_id=worker)
        assert chunk is not None
        starts.append(chunk.start)
        await session.execute(
            text("UPDATE range_chunks SET status = 'done' WHERE id = :i"), {"i": chunk.id}
        )
    assert starts == [0, 1000, 2000]
    assert await chunks.lease(session, worker_id=worker) is None


async def test_a_worker_that_asks_again_gets_the_block_it_already_holds(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await add_chunks(session, job, 0, 1000)
    first = await chunks.lease(session, worker_id=worker)
    assert first is not None
    await chunks.renew(session, chunk_id=first.id, worker_id=worker, next_id=300)
    again = await chunks.lease(session, worker_id=worker)
    assert again is not None and again.id == first.id
    assert again.next_id == 300  # продолжает с сохранённого места
    assert again.attempt == 1  # это не новая попытка


async def test_a_restarted_worker_gets_back_its_expired_block_without_a_new_attempt(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await add_chunks(session, job, 0, 1000)
    first = await chunks.lease(session, worker_id=worker)
    assert first is not None
    await expire(session, first.id)
    again = await chunks.lease(session, worker_id=worker)
    assert again is not None and again.id == first.id and again.attempt == 1
    assert again.lease_expires_at is not None
    assert again.lease_expires_at > datetime.now(UTC)  # аренда продлена


async def test_the_own_block_is_not_returned_when_its_job_is_no_longer_running(
    session: AsyncSession,
) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await add_chunks(session, job, 0)
    assert await chunks.lease(session, worker_id=worker) is not None
    await session.execute(text("UPDATE jobs SET status = 'stopping' WHERE id = :i"), {"i": job})
    assert await chunks.lease(session, worker_id=worker) is None


async def test_resuming_does_not_hand_the_block_to_anyone_else(session: AsyncSession) -> None:
    job = await make_job(session)
    first, second = await make_worker(session, "a"), await make_worker(session, "b")
    await add_chunks(session, job, 0, 1000)
    mine = await chunks.lease(session, worker_id=first)
    assert mine is not None
    await chunks.lease(session, worker_id=first)  # повтор
    other = await chunks.lease(session, worker_id=second)
    assert other is not None and other.id != mine.id


@pytest.mark.parametrize(
    "status",
    ["created", "validating", "pausing", "paused", "stopping", "stopped", "completed", "failed"],
)
async def test_chunks_of_a_job_that_is_not_running_are_not_leased(
    session: AsyncSession, status: str
) -> None:
    job, worker = await make_job(session, status=status), await make_worker(session, "w")
    await add_chunks(session, job, 0)
    assert await chunks.lease(session, worker_id=worker) is None


async def test_finished_chunks_are_never_leased(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await add_chunks(session, job, 0, 1000)
    await session.execute(text("UPDATE range_chunks SET status = 'done' WHERE start = 0"))
    await session.execute(text("UPDATE range_chunks SET status = 'failed' WHERE start = 1000"))
    assert await chunks.lease(session, worker_id=worker) is None


async def test_a_live_lease_is_not_taken_over(session: AsyncSession) -> None:
    job = await make_job(session)
    first, second = await make_worker(session, "a"), await make_worker(session, "b")
    await add_chunks(session, job, 0)
    assert await chunks.lease(session, worker_id=first) is not None
    assert await chunks.lease(session, worker_id=second) is None


async def test_an_expired_lease_goes_to_another_worker_with_a_new_attempt(
    session: AsyncSession,
) -> None:
    job = await make_job(session)
    first, second = await make_worker(session, "a"), await make_worker(session, "b")
    await add_chunks(session, job, 0)
    original = await chunks.lease(session, worker_id=first)
    assert original is not None
    await expire(session, original.id)
    taken = await chunks.lease(session, worker_id=second)
    assert taken is not None
    assert taken.id == original.id
    assert (taken.leased_by, taken.attempt, taken.status) == (second, 2, ChunkStatus.LEASED)
    assert taken.next_id == original.next_id  # продолжаем с сохранённого места


async def test_an_expired_chunk_is_taken_before_a_free_one(session: AsyncSession) -> None:
    job = await make_job(session)
    first, second = await make_worker(session, "a"), await make_worker(session, "b")
    await add_chunks(session, job, 0, 1000)
    abandoned = await chunks.lease(session, worker_id=first)
    assert abandoned is not None and abandoned.start == 0
    await expire(session, abandoned.id)
    chunk = await chunks.lease(session, worker_id=second)
    assert chunk is not None and chunk.start == 0  # хвост упавшего агента, а не 1000


async def test_an_older_job_is_served_first(session: AsyncSession) -> None:
    older, newer = await make_job(session), await make_job(session)
    worker = await make_worker(session, "w")
    await add_chunks(session, newer, 0)
    await add_chunks(session, older, 5000)
    chunk = await chunks.lease(session, worker_id=worker)
    assert chunk is not None and chunk.job_id == older


async def test_a_disabled_worker_gets_nothing(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w", status="disabled")
    await add_chunks(session, job, 0)
    assert await chunks.lease(session, worker_id=worker) is None
    count = await session.scalar(
        select(text("count(*)")).select_from(RangeChunk).where(RangeChunk.status == "leased")
    )
    assert count == 0


async def test_an_unknown_worker_is_an_error(session: AsyncSession) -> None:
    with pytest.raises(WorkerNotFoundError):
        await chunks.lease(session, worker_id=987654321)


async def test_a_job_with_a_worker_list_serves_only_listed_workers(session: AsyncSession) -> None:
    job = await make_job(session)
    listed, other = await make_worker(session, "listed"), await make_worker(session, "other")
    await session.execute(
        text("INSERT INTO job_workers (job_id, worker_id) VALUES (:j, :w)"),
        {"j": job, "w": listed},
    )
    await add_chunks(session, job, 0, 1000)
    assert await chunks.lease(session, worker_id=other) is None
    assert await chunks.lease(session, worker_id=listed) is not None


async def test_a_job_without_a_worker_list_is_open_to_everyone(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "any")
    await add_chunks(session, job, 0)
    assert await chunks.lease(session, worker_id=worker) is not None


async def test_unlisted_worker_skips_to_the_job_it_may_serve(session: AsyncSession) -> None:
    restricted, open_job = await make_job(session), await make_job(session)
    listed, other = await make_worker(session, "listed"), await make_worker(session, "other")
    await session.execute(
        text("INSERT INTO job_workers (job_id, worker_id) VALUES (:j, :w)"),
        {"j": restricted, "w": listed},
    )
    await add_chunks(session, restricted, 0)
    await add_chunks(session, open_job, 0)
    chunk = await chunks.lease(session, worker_id=other)
    assert chunk is not None and chunk.job_id == open_job


async def test_parallel_leases_never_give_the_same_chunk(migrated: Stack) -> None:
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    async with factory() as db, db.begin():
        job = await make_job(db)
        workers = [await make_worker(db, f"par-{i}") for i in range(10)]
        await add_chunks(db, job, *range(0, 6000, 1000))  # 6 блоков на 10 агентов

    async def take(worker_id: int) -> int | None:
        async with factory() as db, db.begin():
            chunk = await chunks.lease(db, worker_id=worker_id)
            return None if chunk is None else chunk.id

    try:
        got = await asyncio.gather(*(take(w) for w in workers))
        taken = [c for c in got if c is not None]
        assert len(taken) == 6  # все блоки розданы
        assert len(set(taken)) == 6  # и ни один не дважды
        assert got.count(None) == 4  # лишние агенты не ждут, а получают «нечего выдавать»
    finally:
        async with factory() as db, db.begin():
            await db.execute(text("DELETE FROM jobs WHERE id = :i"), {"i": job})
            await db.execute(text("DELETE FROM workers WHERE name LIKE 'par-%'"))
        await engine.dispose()


# --- мало места на диске агента (5.14) ------------------------------------------------------


GIB = 1024**3


async def set_disk_free(session: AsyncSession, worker_id: int, free: int | None) -> None:
    await session.execute(
        text("UPDATE workers SET disk_free = :f WHERE id = :i"), {"f": free, "i": worker_id}
    )


async def test_an_agent_with_too_little_free_space_gets_no_block(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "full")
    await add_chunks(session, job, 0)
    await set_disk_free(session, worker, GIB - 1)
    assert await chunks.lease(session, worker_id=worker, min_free_bytes=GIB) is None
    status = await session.scalar(text("SELECT status FROM range_chunks"))
    assert status == "pending"  # блок остался свободным для других


async def test_exactly_the_threshold_is_enough(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "edge")
    await add_chunks(session, job, 0)
    await set_disk_free(session, worker, GIB)
    assert await chunks.lease(session, worker_id=worker, min_free_bytes=GIB) is not None


async def test_unknown_free_space_or_no_threshold_does_not_stop_the_lease(
    session: AsyncSession,
) -> None:
    job = await make_job(session)
    unknown, known = await make_worker(session, "unknown"), await make_worker(session, "known")
    await add_chunks(session, job, 0, 1000)
    await set_disk_free(session, unknown, None)
    await set_disk_free(session, known, 1)
    assert await chunks.lease(session, worker_id=unknown, min_free_bytes=GIB) is not None
    assert await chunks.lease(session, worker_id=known) is not None  # порога нет


async def test_a_full_agent_leaves_the_block_to_another_one(session: AsyncSession) -> None:
    job = await make_job(session)
    full, roomy = await make_worker(session, "full"), await make_worker(session, "roomy")
    await add_chunks(session, job, 0)
    await set_disk_free(session, full, 10)
    await set_disk_free(session, roomy, 50 * GIB)
    assert await chunks.lease(session, worker_id=full, min_free_bytes=GIB) is None
    taken = await chunks.lease(session, worker_id=roomy, min_free_bytes=GIB)
    assert taken is not None and taken.leased_by == roomy


async def test_the_agent_gets_blocks_again_when_space_is_freed(session: AsyncSession) -> None:
    job, worker = await make_job(session), await make_worker(session, "w")
    await add_chunks(session, job, 0)
    await set_disk_free(session, worker, 10)
    assert await chunks.lease(session, worker_id=worker, min_free_bytes=GIB) is None
    await set_disk_free(session, worker, 10 * GIB)
    assert await chunks.lease(session, worker_id=worker, min_free_bytes=GIB) is not None
