import asyncio

import pytest
from coordinator.background.producer import (
    PRODUCER_LOCK_ID,
    ProduceResult,
    produce,
    producer_loop,
    reserve_target,
)
from coordinator.config import Settings
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.ranges import MAX_ID
from coordinator_stack import Stack
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


def settings(**over: object) -> Settings:
    base = {"database_url": "postgresql+asyncpg://u:p@h/d"}
    return Settings(_env_file=None, **(base | over))  # type: ignore[arg-type, call-arg]


async def scalar(session: AsyncSession, sql: str, **params: object) -> object:
    return await session.scalar(text(sql), params)


async def make_job(
    session: AsyncSession,
    *,
    status: str = "running",
    start: int = 0,
    end: int | None = None,
    chunk_size: int = 100,
) -> int:
    return int(
        await scalar(
            session,
            "INSERT INTO jobs (name, range_start, range_end, status, chunk_size) "
            "VALUES ('j', :s, :e, :st, :c) RETURNING id",
            s=start,
            e=end,
            st=status,
            c=chunk_size,
        )  # type: ignore[arg-type]
    )


async def add_chunk(session: AsyncSession, job: int, start: int, end: int, status: str) -> None:
    await session.execute(
        text(
            'INSERT INTO range_chunks (job_id, start, "end", next_id, status) '
            "VALUES (:j, :s, :e, :s, :st)"
        ),
        {"j": job, "s": start, "e": end, "st": status},
    )


async def add_worker(session: AsyncSession, name: str, status: str = "online") -> None:
    await session.execute(
        text("INSERT INTO workers (name, threads, status) VALUES (:n, 4, :s)"),
        {"n": name, "s": status},
    )


async def chunk_starts(session: AsyncSession, job: int) -> list[tuple[int, int, str]]:
    rows = await session.execute(
        text('SELECT start, "end", status FROM range_chunks WHERE job_id = :j ORDER BY start'),
        {"j": job},
    )
    return [(r[0], r[1], r[2]) for r in rows]


def test_the_reserve_is_per_agent_with_a_floor_of_one_agent() -> None:
    assert reserve_target(settings(), 3) == 6
    assert reserve_target(settings(), 0) == 2  # агентов нет: запас как на одного
    assert reserve_target(settings(producer_reserve_per_agent=5), 4) == 20


async def test_an_infinite_job_gets_blocks_up_to_the_reserve_right_after_the_last_one(
    session: AsyncSession,
) -> None:
    for name in ("a", "b", "c"):
        await add_worker(session, name)
    job = await make_job(session, start=1000, chunk_size=100)
    await add_chunk(session, job, 1000, 1099, "pending")
    await add_chunk(session, job, 1100, 1199, "pending")

    result = await produce(session, settings())  # 3 агента: запас 6, свободных 2, надо 4
    assert result == ProduceResult(chunks_created=4, jobs_extended=1)
    assert [(s, e) for s, e, _ in await chunk_starts(session, job)] == [
        (1000, 1099),
        (1100, 1199),
        (1200, 1299),
        (1300, 1399),
        (1400, 1499),
        (1500, 1599),
    ]


async def test_a_job_without_any_chunks_starts_from_its_range_start(session: AsyncSession) -> None:
    await add_worker(session, "solo")
    job = await make_job(session, start=500, chunk_size=50)
    assert (await produce(session, settings())).chunks_created == 2
    assert [(s, e) for s, e, _ in await chunk_starts(session, job)] == [(500, 549), (550, 599)]


async def test_a_second_pass_changes_nothing_when_the_reserve_is_full(
    session: AsyncSession,
) -> None:
    await add_worker(session, "solo")
    job = await make_job(session)
    assert (await produce(session, settings())).chunks_created == 2
    assert (await produce(session, settings())).idle
    assert len(await chunk_starts(session, job)) == 2


async def test_taken_blocks_are_replaced_so_the_reserve_stays_full(session: AsyncSession) -> None:
    await add_worker(session, "solo")
    job = await make_job(session)
    await produce(session, settings())
    await session.execute(
        text(
            "UPDATE range_chunks SET status = 'leased', lease_expires_at = now() + interval '1 h', "
            "leased_by = (SELECT id FROM workers LIMIT 1) WHERE start = 0"
        )
    )
    assert (await produce(session, settings())).chunks_created == 1
    statuses = [status for _, _, status in await chunk_starts(session, job)]
    assert statuses == ["leased", "pending", "pending"]


async def test_only_running_jobs_get_blocks(session: AsyncSession) -> None:
    await add_worker(session, "solo")
    jobs = {
        status: await make_job(session, status=status)
        for status in ("created", "paused", "pausing", "stopped", "completed", "failed")
    }
    running = await make_job(session)
    assert (await produce(session, settings())).jobs_extended == 1
    assert await chunk_starts(session, running)
    for status, job in jobs.items():
        assert await chunk_starts(session, job) == [], status


async def test_a_finite_job_that_is_fully_cut_gets_nothing(session: AsyncSession) -> None:
    await add_worker(session, "solo")
    job = await make_job(session, start=0, end=199, chunk_size=100)
    await add_chunk(session, job, 0, 99, "done")
    await add_chunk(session, job, 100, 199, "done")
    assert (await produce(session, settings())).idle
    assert len(await chunk_starts(session, job)) == 2


async def test_a_finite_job_cut_gradually_is_finished_without_overshooting(
    session: AsyncSession,
) -> None:
    await add_worker(session, "solo")
    job = await make_job(session, start=0, end=249, chunk_size=100)
    await add_chunk(session, job, 0, 99, "done")
    result = await produce(session, settings())  # свободных 0, запас 2, а осталось 150 id
    assert result.chunks_created == 2
    assert [(s, e) for s, e, _ in await chunk_starts(session, job)] == [
        (0, 99),
        (100, 199),
        (200, 249),  # последний блок короче и не выходит за конец диапазона
    ]


async def test_the_producer_stops_at_the_top_id(session: AsyncSession) -> None:
    await add_worker(session, "solo")
    job = await make_job(session, start=MAX_ID - 150, chunk_size=100)
    result = await produce(session, settings())
    assert result.chunks_created == 2
    assert (await chunk_starts(session, job))[-1][1] == MAX_ID
    assert (await produce(session, settings())).idle  # дальше резать нечего


async def test_agents_offline_do_not_count_toward_the_reserve(session: AsyncSession) -> None:
    await add_worker(session, "on")
    await add_worker(session, "off1", "offline")
    await add_worker(session, "off2", "offline")
    job = await make_job(session)
    await produce(session, settings())
    assert len(await chunk_starts(session, job)) == 2  # запас на одного агента


async def test_each_running_job_gets_its_own_reserve(session: AsyncSession) -> None:
    await add_worker(session, "solo")
    first, second = await make_job(session, start=0), await make_job(session, start=100_000)
    assert (await produce(session, settings())).jobs_extended == 2
    assert len(await chunk_starts(session, first)) == len(await chunk_starts(session, second)) == 2


async def test_a_pass_writes_an_event_with_the_numbers(session: AsyncSession) -> None:
    await add_worker(session, "solo")
    await make_job(session)
    await produce(session, settings())
    row = (
        await session.execute(
            text("SELECT operation, message FROM events WHERE operation LIKE 'chunks_%'")
        )
    ).one()
    assert row[0] == "chunks_produced"
    assert "2 chunks from 0" in row[1]
    await produce(session, settings())
    assert (
        await scalar(session, "SELECT count(*) FROM events WHERE operation = 'chunks_produced'")
        == 1
    )


async def test_only_one_producer_works_at_a_time(migrated: Stack) -> None:
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    try:
        async with factory() as holder, holder.begin():
            await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": PRODUCER_LOCK_ID})
            async with factory() as second, second.begin():
                assert (await produce(second, settings())).idle
    finally:
        await engine.dispose()


async def test_the_background_loop_keeps_the_reserve_by_itself(migrated: Stack) -> None:
    cfg = settings(
        database_url=migrated.database_url,
        producer_interval_s=0.05,
        producer_reserve_per_agent=3,
    )
    engine = create_engine(migrated.database_url)
    factory = create_session_factory(engine)
    stop = asyncio.Event()
    try:
        async with factory() as setup, setup.begin():
            await add_worker(setup, "loop-w")
            job = await make_job(setup, start=7_000_000)
        task = asyncio.create_task(producer_loop(factory, cfg, stop))
        found = 0
        for _ in range(60):
            async with factory() as check:
                found = int(
                    await scalar(
                        check, "SELECT count(*) FROM range_chunks WHERE job_id = :j", j=job
                    )  # type: ignore[arg-type]
                )
            if found >= 3:
                break
            await asyncio.sleep(0.05)
        stop.set()
        await asyncio.wait_for(task, timeout=2)
        assert found >= 3  # запас 3 на одного онлайн-агента (на стенде могут быть и другие)
        async with factory() as cleanup, cleanup.begin():
            await cleanup.execute(text("DELETE FROM jobs WHERE id = :i"), {"i": job})
            await cleanup.execute(text("DELETE FROM workers WHERE name = 'loop-w'"))
    finally:
        await engine.dispose()
