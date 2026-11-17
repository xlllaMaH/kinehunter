"""Создание задания (6.02): сервис и `POST /api/jobs`."""

import pytest
from coordinator.db.repo import chunks, workers
from coordinator.domain.limits import JobLimits
from coordinator.domain.ranges import IdRange
from coordinator.services import jobs as jobs_service
from coordinator.services.jobs import JobValidationError, WorkerAssignment
from coordinator_stack import Api
from shared.statuses import ChunkStatus, JobStatus
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def chunk_rows(session: AsyncSession, job_id: int) -> list[tuple[int, int, int, str]]:
    rows = await session.execute(
        text(
            'SELECT start, "end", next_id, status FROM range_chunks '
            "WHERE job_id = :i ORDER BY start"
        ),
        {"i": job_id},
    )
    return [tuple(r) for r in rows]  # type: ignore[misc]


async def test_a_finite_job_gets_all_its_chunks(session: AsyncSession) -> None:
    job, created = await jobs_service.create_job(
        session, IdRange(0, 2499), name="finite", chunk_size=1000
    )
    assert created == 3
    assert (job.name, job.range_start, job.range_end, job.status) == (
        "finite",
        0,
        2499,
        JobStatus.CREATED,
    )
    assert job.started_at is None
    assert await chunk_rows(session, job.id) == [
        (0, 999, 0, "pending"),
        (1000, 1999, 1000, "pending"),
        (2000, 2499, 2000, "pending"),
    ]


async def test_an_infinite_job_gets_only_the_first_chunks(session: AsyncSession) -> None:
    job, created = await jobs_service.create_job(
        session, IdRange(500, None), name="infinite", chunk_size=100, first_chunks=4
    )
    assert created == 4
    rows = await chunk_rows(session, job.id)
    assert (rows[0][0], rows[-1][1]) == (500, 899)


async def test_a_huge_finite_range_is_cut_in_portions_instead_of_refused(
    session: AsyncSession,
) -> None:
    job, created = await jobs_service.create_job(
        session, IdRange(0, 10**12), name="huge", chunk_size=1000, first_chunks=5
    )
    assert created == 5
    assert job.range_end == 10**12


async def test_autostart_runs_the_job_through_validating(session: AsyncSession) -> None:
    job, _ = await jobs_service.create_job(
        session, IdRange(0, 99), name="auto", chunk_size=50, autostart=True
    )
    assert job.status is JobStatus.RUNNING
    assert job.started_at is not None
    ops = await session.scalars(
        text("SELECT operation FROM events WHERE job_id = :i ORDER BY id").bindparams(i=job.id)
    )
    assert list(ops) == ["job.created", "job.validating", "job.running"]


@pytest.mark.parametrize("chunk_size", [0, -5])
async def test_a_bad_chunk_size_is_refused(session: AsyncSession, chunk_size: int) -> None:
    with pytest.raises(JobValidationError, match="chunk_size"):
        await jobs_service.create_job(session, IdRange(0, 99), name="bad", chunk_size=chunk_size)


async def test_a_blank_name_and_zero_first_chunks_are_refused(session: AsyncSession) -> None:
    with pytest.raises(JobValidationError, match="name"):
        await jobs_service.create_job(session, IdRange(0, 99), name="   ")
    with pytest.raises(JobValidationError, match="first_chunks"):
        await jobs_service.create_job(session, IdRange(0, 99), name="x", first_chunks=0)


async def test_workers_and_their_threads_are_validated_and_saved(session: AsyncSession) -> None:
    w1 = (await workers.register(session, name="jc-a", threads=4)).worker.id
    w2 = (await workers.register(session, name="jc-b", threads=4)).worker.id
    job, _ = await jobs_service.create_job(
        session,
        IdRange(0, 99),
        name="w",
        workers=[WorkerAssignment(w1, 8), WorkerAssignment(w2)],
        limits=JobLimits(rps=5, threads=3),
    )
    rows = await session.execute(
        text("SELECT worker_id, threads FROM job_workers WHERE job_id = :i ORDER BY worker_id"),
        {"i": job.id},
    )
    assert [tuple(r) for r in rows] == [(w1, 8), (w2, None)]
    assert job.limits == {"rps": 5.0, "threads": 3}

    with pytest.raises(JobValidationError, match="unknown workers"):
        await jobs_service.create_job(
            session, IdRange(0, 9), name="x", workers=[WorkerAssignment(999_999)]
        )
    with pytest.raises(JobValidationError, match="twice"):
        await jobs_service.create_job(
            session, IdRange(0, 9), name="x", workers=[WorkerAssignment(w1), WorkerAssignment(w1)]
        )
    with pytest.raises(JobValidationError, match="threads"):
        await jobs_service.create_job(
            session, IdRange(0, 9), name="x", workers=[WorkerAssignment(w1, 0)]
        )


async def test_an_agent_can_lease_a_block_of_a_started_job(session: AsyncSession) -> None:
    job, _ = await jobs_service.create_job(
        session, IdRange(0, 1999), name="leasable", chunk_size=1000, autostart=True
    )
    worker = (await workers.register(session, name="job-agent", threads=4)).worker
    chunk = await chunks.lease(session, worker_id=worker.id)
    assert chunk is not None and chunk.job_id == job.id
    assert (chunk.start, chunk.end, chunk.status) == (0, 999, ChunkStatus.LEASED)


# --- HTTP ------------------------------------------------------------------------------------


async def test_post_creates_a_job(api: Api) -> None:
    response = await api.client.post(
        "/api/jobs",
        json={
            "name": "via api",
            "range_start": 0,
            "range_end": 299,
            "chunk_size": 100,
            "limits": {"rps": 10},
            "autostart": True,
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "running"
    assert body["limits"]["rps"] == 10
    assert body["workers"] == []


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "x", "range_start": 10, "range_end": 5},
        {"name": "x", "chunk_size": 0},
        {"name": "x", "limits": {"rps": 100000}},
        {"name": "x", "limits": {"colour": "red"}},
        {"name": "x", "workers": [{"worker_id": 987654, "threads": 4}]},
        {"name": ""},
        {"name": "x", "surprise": 1},
    ],
)
async def test_post_refuses_bad_input_with_422(api: Api, payload: dict[str, object]) -> None:
    response = await api.client.post("/api/jobs", json=payload)
    assert response.status_code == 422
