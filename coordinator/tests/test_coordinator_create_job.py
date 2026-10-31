import importlib.util
from types import ModuleType

import pytest
from coordinator.db.repo import chunks, workers
from coordinator.domain.chunking import ChunkingError
from coordinator.domain.ranges import IdRange, RangeError
from coordinator_stack import ROOT, Stack
from shared.statuses import ChunkStatus, JobStatus
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "create_job_script", ROOT / "scripts/create_job.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = load_script()


def parse(*argv: str):  # type: ignore[no-untyped-def]
    return script.build_parser().parse_args(list(argv))


# --- разбор аргументов (без БД) -------------------------------------------------------------


def test_the_range_comes_from_the_bracket_notation() -> None:
    assert script.resolve_range(parse("--range", "[5,99]")) == IdRange(5, 99)
    assert script.resolve_range(parse("--range", "1000")) == IdRange(1000, None)


def test_the_range_comes_from_from_and_to() -> None:
    assert script.resolve_range(parse("--from", "5", "--to", "99")) == IdRange(5, 99)
    assert script.resolve_range(parse("--from", "5")) == IdRange(5, None)
    assert script.resolve_range(parse("--to", "99")) == IdRange(0, 99)


def test_no_range_means_from_zero_to_infinity() -> None:
    assert script.resolve_range(parse()) == IdRange(0, None)


def test_range_and_from_to_cannot_be_mixed() -> None:
    with pytest.raises(RangeError, match="not both"):
        script.resolve_range(parse("--range", "[0,9]", "--from", "1"))


def test_defaults() -> None:
    args = parse()
    assert (args.chunk_size, args.first_chunks, args.status) == (1000, 10, "running")


async def test_a_bad_range_exits_with_code_2_without_touching_the_database() -> None:
    assert await script.main(["--range", "[10,5]"]) == 2
    assert await script.main(["--range", "nonsense"]) == 2


# --- создание задания и блоков --------------------------------------------------------------


@pytest.mark.integration
async def test_a_finite_job_gets_all_its_chunks(session: AsyncSession) -> None:
    job_id, created = await script.create_job(
        session,
        IdRange(0, 2499),
        chunk_size=1000,
        name="finite",
        status=JobStatus.RUNNING,
        first_chunks=10,
    )
    assert created == 3
    job = (
        await session.execute(
            text(
                "SELECT name, range_start, range_end, status, chunk_size, started_at "
                "FROM jobs WHERE id = :i"
            ),
            {"i": job_id},
        )
    ).one()
    assert (job.name, job.range_start, job.range_end, job.status, job.chunk_size) == (
        "finite",
        0,
        2499,
        "running",
        1000,
    )
    assert job.started_at is not None
    rows = (
        await session.execute(
            text(
                'SELECT start, "end", next_id, status FROM range_chunks '
                "WHERE job_id = :i ORDER BY start"
            ),
            {"i": job_id},
        )
    ).all()
    assert [tuple(r) for r in rows] == [
        (0, 999, 0, "pending"),
        (1000, 1999, 1000, "pending"),
        (2000, 2499, 2000, "pending"),
    ]


@pytest.mark.integration
async def test_an_infinite_job_gets_only_the_first_chunks(session: AsyncSession) -> None:
    job_id, created = await script.create_job(
        session,
        IdRange(500, None),
        chunk_size=100,
        name="infinite",
        status=JobStatus.RUNNING,
        first_chunks=4,
    )
    assert created == 4
    row = (
        await session.execute(
            text(
                'SELECT range_end, min(start) AS lo, max("end") AS hi FROM jobs j '
                "JOIN range_chunks c ON c.job_id = j.id WHERE j.id = :i GROUP BY range_end"
            ),
            {"i": job_id},
        )
    ).one()
    assert (row.range_end, row.lo, row.hi) == (None, 500, 899)


@pytest.mark.integration
async def test_a_job_that_is_not_running_has_no_start_time(session: AsyncSession) -> None:
    job_id, _ = await script.create_job(
        session,
        IdRange(0, 99),
        chunk_size=50,
        name="draft",
        status=JobStatus.CREATED,
        first_chunks=1,
    )
    started = await session.scalar(text("SELECT started_at FROM jobs WHERE id = :i"), {"i": job_id})
    assert started is None


@pytest.mark.integration
async def test_a_huge_finite_range_is_refused_instead_of_eating_memory(
    session: AsyncSession,
) -> None:
    with pytest.raises(ChunkingError, match="next_chunks"):
        await script.create_job(
            session,
            IdRange(0, 10**12),
            chunk_size=1000,
            name="huge",
            status=JobStatus.RUNNING,
            first_chunks=10,
        )


@pytest.mark.integration
@pytest.mark.parametrize("chunk_size", [0, -5])
async def test_a_bad_chunk_size_is_refused(session: AsyncSession, chunk_size: int) -> None:
    with pytest.raises(ChunkingError, match="chunk_size"):
        await script.create_job(
            session,
            IdRange(0, 99),
            chunk_size=chunk_size,
            name="bad",
            status=JobStatus.RUNNING,
            first_chunks=1,
        )


@pytest.mark.integration
async def test_the_first_chunks_count_must_be_positive(session: AsyncSession) -> None:
    with pytest.raises(ChunkingError, match="first_chunks"):
        await script.create_job(
            session,
            IdRange(0, None),
            chunk_size=10,
            name="bad",
            status=JobStatus.RUNNING,
            first_chunks=0,
        )


@pytest.mark.integration
async def test_an_agent_can_lease_a_block_of_the_created_job(session: AsyncSession) -> None:
    job_id, _ = await script.create_job(
        session,
        IdRange(0, 1999),
        chunk_size=1000,
        name="leasable",
        status=JobStatus.RUNNING,
        first_chunks=1,
    )
    registration = await workers.register(session, name="job-agent", threads=4)
    chunk = await chunks.lease(session, worker_id=registration.worker.id)
    assert chunk is not None and chunk.job_id == job_id
    assert (chunk.start, chunk.end, chunk.status) == (0, 999, ChunkStatus.LEASED)


@pytest.mark.integration
async def test_the_command_line_creates_a_job_in_the_database(migrated: Stack) -> None:
    code = await script.main(["--range", "[0,299]", "--chunk-size", "100", "--name", "cli"])
    assert code == 0
    from coordinator.db.session import create_engine

    engine = create_engine(migrated.database_url)
    try:
        async with engine.connect() as conn:
            count = await conn.scalar(
                text(
                    "SELECT count(*) FROM range_chunks c JOIN jobs j ON j.id = c.job_id "
                    "WHERE j.name = 'cli'"
                )
            )
    finally:
        await engine.dispose()
    assert count == 3
