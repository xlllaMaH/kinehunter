import re
from enum import StrEnum

import pytest
from shared.statuses import ChunkStatus, DownloadStatus, ItemStatus, JobStatus, WorkerStatus

PLAN_JOB = "created validating running pausing paused stopping stopped completed failed"
PLAN_ITEM = (
    "pending checking not_found found download_queued downloading completed skipped "
    "forbidden rate_limited retry_wait failed cancelled"
)


def test_job_statuses_match_plan() -> None:
    assert [s.value for s in JobStatus] == PLAN_JOB.split()


def test_item_statuses_match_plan() -> None:
    assert [s.value for s in ItemStatus] == PLAN_ITEM.split()


def test_chunk_statuses() -> None:
    assert [s.value for s in ChunkStatus] == ["pending", "leased", "done", "failed"]


def test_download_statuses() -> None:
    assert [s.value for s in DownloadStatus] == ["downloading", "completed", "failed"]


def test_worker_statuses() -> None:
    assert [s.value for s in WorkerStatus] == ["online", "offline", "disabled"]


@pytest.mark.parametrize("enum", [JobStatus, ChunkStatus, DownloadStatus, ItemStatus, WorkerStatus])
def test_values_are_unique_lowercase_snake_case_strings(enum: type[StrEnum]) -> None:
    values = [s.value for s in enum]
    assert len(values) == len(set(values))
    assert all(re.fullmatch(r"[a-z]+(_[a-z]+)*", v) for v in values)
    assert all(isinstance(s, str) for s in enum)
