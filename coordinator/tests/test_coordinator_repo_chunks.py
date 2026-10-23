import asyncio

import pytest
from coordinator.db.models import RangeChunk
from coordinator.db.repo import chunks
from coordinator.db.repo.chunks import ChunkOverlapError, JobNotFoundError
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.chunking import ChunkSpec, split_range
from coordinator.domain.ranges import IdRange
from coordinator_stack import Stack
from shared.statuses import ChunkStatus
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def make_job(session: AsyncSession, start: int = 0, end: int | None = 9999) -> int:
    job_id = await session.scalar(
        text("INSERT INTO jobs (name, range_start, range_end) VALUES ('j', :s, :e) RETURNING id"),
        {"s": start, "e": end},
    )
    assert job_id is not None
    return int(job_id)


async def stored(session: AsyncSession, job_id: int) -> list[tuple[int, int]]:
    rows = await session.execute(
        select(RangeChunk.start, RangeChunk.end)
        .where(RangeChunk.job_id == job_id)
        .order_by(RangeChunk.start)
    )
    return [(s, e) for s, e in rows.all()]


def specs(*bounds: tuple[int, int]) -> list[ChunkSpec]:
    return [ChunkSpec(s, e) for s, e in bounds]


async def test_new_chunks_are_pending_and_start_from_their_first_id(session: AsyncSession) -> None:
    job_id = await make_job(session)
    assert await chunks.create_many(session, job_id, specs((0, 999), (1000, 1999))) == 2
    rows = (await session.scalars(select(RangeChunk).where(RangeChunk.job_id == job_id))).all()
    assert sorted((c.start, c.end, c.next_id) for c in rows) == [(0, 999, 0), (1000, 1999, 1000)]
    assert all(c.status is ChunkStatus.PENDING for c in rows)
    assert all(c.leased_by is None and c.lease_expires_at is None and c.attempt == 0 for c in rows)


async def test_repeating_the_call_skips_duplicates(session: AsyncSession) -> None:
    job_id = await make_job(session)
    batch = specs((0, 999), (1000, 1999), (2000, 2999))
    assert await chunks.create_many(session, job_id, batch) == 3
    assert await chunks.create_many(session, job_id, batch) == 0
    assert await stored(session, job_id) == [(0, 999), (1000, 1999), (2000, 2999)]


async def test_a_retry_after_a_crash_adds_only_the_missing_chunks(session: AsyncSession) -> None:
    job_id = await make_job(session)
    await chunks.create_many(session, job_id, specs((0, 999), (1000, 1999)))
    full = specs((0, 999), (1000, 1999), (2000, 2999), (3000, 3999))
    assert await chunks.create_many(session, job_id, full) == 2
    assert len(await stored(session, job_id)) == 4


async def test_a_chunk_with_other_bounds_over_the_same_ids_is_refused(
    session: AsyncSession,
) -> None:
    job_id = await make_job(session)
    await chunks.create_many(session, job_id, specs((0, 999)))
    for clash in [(500, 1499), (0, 499), (999, 1500), (0, 2000)]:
        with pytest.raises(ChunkOverlapError, match="overlaps"):
            await chunks.create_many(session, job_id, specs(clash))
    assert await stored(session, job_id) == [(0, 999)]  # ничего не добавилось


async def test_a_refused_batch_adds_nothing_even_for_its_valid_part(session: AsyncSession) -> None:
    job_id = await make_job(session)
    await chunks.create_many(session, job_id, specs((1000, 1999)))
    with pytest.raises(ChunkOverlapError):
        await chunks.create_many(session, job_id, specs((0, 999), (1500, 2500)))
    assert await stored(session, job_id) == [(1000, 1999)]


async def test_chunks_of_one_batch_must_not_overlap_each_other(session: AsyncSession) -> None:
    job_id = await make_job(session)
    with pytest.raises(ChunkOverlapError, match="overlap"):
        await chunks.create_many(session, job_id, specs((0, 999), (999, 1999)))


async def test_chunks_may_be_given_in_any_order(session: AsyncSession) -> None:
    job_id = await make_job(session)
    assert await chunks.create_many(session, job_id, specs((1000, 1999), (0, 999))) == 2


async def test_neighbouring_jobs_do_not_clash(session: AsyncSession) -> None:
    first, second = await make_job(session), await make_job(session)
    assert await chunks.create_many(session, first, specs((0, 999))) == 1
    assert await chunks.create_many(session, second, specs((0, 999))) == 1


async def test_chunks_must_lie_inside_the_job_range(session: AsyncSession) -> None:
    job_id = await make_job(session, start=100, end=999)
    for outside in [(0, 99), (50, 150), (900, 1000)]:
        with pytest.raises(ValueError, match="outside"):
            await chunks.create_many(session, job_id, specs(outside))
    assert await chunks.create_many(session, job_id, specs((100, 999))) == 1


async def test_an_infinite_job_accepts_chunks_far_above_its_start(session: AsyncSession) -> None:
    job_id = await make_job(session, start=10, end=None)
    assert await chunks.create_many(session, job_id, specs((10**9, 10**9 + 999))) == 1
    with pytest.raises(ValueError, match="outside"):
        await chunks.create_many(session, job_id, specs((0, 9)))


async def test_unknown_job_and_empty_batch(session: AsyncSession) -> None:
    with pytest.raises(JobNotFoundError):
        await chunks.create_many(session, 987654321, specs((0, 9)))
    job_id = await make_job(session)
    assert await chunks.create_many(session, job_id, []) == 0


async def test_the_result_of_chunking_is_stored_as_is(session: AsyncSession) -> None:
    job_id = await make_job(session, start=5, end=2500)
    cut = split_range(IdRange(5, 2500), 1000)
    assert await chunks.create_many(session, job_id, cut) == 3
    assert await stored(session, job_id) == [(5, 1004), (1005, 2004), (2005, 2500)]


async def test_a_big_batch_does_not_hit_the_query_parameter_limit(session: AsyncSession) -> None:
    job_id = await make_job(session, start=0, end=None)
    cut = split_range(IdRange(0, 12_000 * 10 - 1), 10)  # 12 000 блоков, 48 000 параметров
    assert await chunks.create_many(session, job_id, cut) == 12_000
    total = await session.scalar(
        select(func.count()).select_from(RangeChunk).where(RangeChunk.job_id == job_id)
    )
    assert total == 12_000


async def test_concurrent_creators_of_the_same_chunks_do_not_duplicate_them(
    migrated: Stack,
) -> None:
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    async with factory() as db, db.begin():
        job_id = await make_job(db, start=0, end=None)
    batch = split_range(IdRange(0, 3999), 100)  # 40 блоков

    async def creator() -> int:
        async with factory() as db, db.begin():
            return await chunks.create_many(db, job_id, batch)

    try:
        added = await asyncio.gather(*(creator() for _ in range(6)))
        assert sum(added) == 40  # каждый блок создан ровно один раз
        async with factory() as db:
            total = await db.scalar(
                select(func.count()).select_from(RangeChunk).where(RangeChunk.job_id == job_id)
            )
            assert total == 40
    finally:
        async with factory() as db, db.begin():
            await db.execute(text("DELETE FROM jobs WHERE id = :i"), {"i": job_id})
            await db.execute(delete(RangeChunk).where(RangeChunk.job_id == job_id))
        await engine.dispose()
