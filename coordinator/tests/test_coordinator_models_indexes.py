import pytest
from coordinator.db.models import Base
from sqlalchemy import UniqueConstraint


def unique_constraints(table: str) -> dict[str, list[str]]:
    return {
        c.name: [col.name for col in c.columns]
        for c in Base.metadata.tables[table].constraints
        if isinstance(c, UniqueConstraint)
    }


def indexes(table: str) -> dict[str, list[str]]:
    return {i.name: [c.name for c in i.columns] for i in Base.metadata.tables[table].indexes}


@pytest.mark.parametrize(
    ("table", "name", "columns"),
    [
        ("items", "uq_items_job_id_external_id", ["job_id", "external_id"]),
        ("range_chunks", "uq_range_chunks_job_id_start_end", ["job_id", "start", "end"]),
        ("files", "uq_files_download_id_path", ["download_id", "path"]),
    ],
)
def test_planned_unique_constraints(table: str, name: str, columns: list[str]) -> None:
    assert unique_constraints(table)[name] == columns


@pytest.mark.parametrize(
    ("table", "name", "columns"),
    [
        ("range_chunks", "ix_range_chunks_job_id_status_start", ["job_id", "status", "start"]),
        ("items", "ix_items_job_id_status", ["job_id", "status"]),
        ("events", "ix_events_ts", ["ts"]),
        ("events", "ix_events_job_id_ts", ["job_id", "ts"]),
        ("audit_log", "ix_audit_log_ts", ["ts"]),
    ],
)
def test_planned_indexes(table: str, name: str, columns: list[str]) -> None:
    assert indexes(table)[name] == columns


def test_earlier_constraints_and_indexes_are_kept() -> None:
    assert "uq_job_workers_job_id_worker_id" in unique_constraints("job_workers")
    assert "uq_media_metadata_item_id" in unique_constraints("media_metadata")
    assert "uq_workers_name" in unique_constraints("workers")
    assert "uq_downloads_item_id_active" in indexes("downloads")
    assert "ix_jobs_status" in indexes("jobs")
    assert "ix_worker_metrics_worker_id_ts" in indexes("worker_metrics")


def test_all_unique_and_index_names_follow_the_convention() -> None:
    for table in Base.metadata.sorted_tables:
        for name in unique_constraints(table.name):
            assert name.startswith(f"uq_{table.name}_"), name
        for name in indexes(table.name):
            assert name.startswith(("ix_", "uq_")), name
            assert f"{table.name}_" in name, name
