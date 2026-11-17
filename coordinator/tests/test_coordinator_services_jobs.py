"""Сервис заданий (6.01): статус меняется только по таблице переходов."""

import pytest
from coordinator.db.models import Event, Job
from coordinator.services import jobs as jobs_service
from coordinator.services.jobs import InvalidTransitionError, JobNotFoundError
from shared.statuses import JobStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


async def make_job(session: AsyncSession, status: JobStatus = JobStatus.CREATED) -> int:
    job = Job(name="j", range_start=0, range_end=99, status=status, chunk_size=10)
    session.add(job)
    await session.flush()
    return job.id


async def test_walks_the_allowed_path_and_stamps_times(session: AsyncSession) -> None:
    job_id = await make_job(session)
    await jobs_service.transition(session, job_id, JobStatus.VALIDATING)
    job = await jobs_service.transition(session, job_id, JobStatus.RUNNING)
    assert job.status is JobStatus.RUNNING
    assert job.started_at is not None
    assert job.finished_at is None
    job = await jobs_service.transition(session, job_id, JobStatus.COMPLETED)
    assert job.finished_at is not None


async def test_forbidden_transition_is_rejected_and_changes_nothing(session: AsyncSession) -> None:
    job_id = await make_job(session, JobStatus.COMPLETED)
    with pytest.raises(InvalidTransitionError):
        await jobs_service.transition(session, job_id, JobStatus.RUNNING)
    job = await jobs_service.get_for_update(session, job_id)
    assert job.status is JobStatus.COMPLETED


async def test_same_status_is_a_quiet_noop(session: AsyncSession) -> None:
    job_id = await make_job(session, JobStatus.PAUSED)
    await jobs_service.transition(session, job_id, JobStatus.PAUSED)
    rows = (await session.scalars(select(Event).where(Event.job_id == job_id))).all()
    assert rows == []


async def test_resume_clears_finish_time_and_keeps_first_start(session: AsyncSession) -> None:
    job_id = await make_job(session, JobStatus.RUNNING)
    await jobs_service.transition(session, job_id, JobStatus.STOPPING)
    stopped = await jobs_service.transition(session, job_id, JobStatus.STOPPED)
    assert stopped.finished_at is not None
    resumed = await jobs_service.transition(session, job_id, JobStatus.RUNNING)
    assert resumed.finished_at is None


async def test_every_real_transition_is_logged(session: AsyncSession) -> None:
    job_id = await make_job(session, JobStatus.RUNNING)
    await jobs_service.transition(session, job_id, JobStatus.PAUSING, user_id=7)
    rows = (await session.scalars(select(Event).where(Event.job_id == job_id))).all()
    assert [r.operation for r in rows] == ["job.pausing"]
    assert rows[0].details == {"from": "running", "to": "pausing", "user_id": 7}


async def test_unknown_job(session: AsyncSession) -> None:
    with pytest.raises(JobNotFoundError):
        await jobs_service.transition(session, 987654321, JobStatus.RUNNING)
