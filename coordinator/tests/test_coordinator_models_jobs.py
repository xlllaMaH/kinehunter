from coordinator.db.models import Base, Job, JobWorker
from shared.statuses import JobStatus
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.schema import CreateTable


def ddl(model: type[Job]) -> str:
    return str(CreateTable(model.__table__).compile(dialect=postgresql.dialect()))


def test_tables_are_registered_in_metadata() -> None:
    assert {"jobs", "job_workers"} <= set(Base.metadata.tables)


def test_job_columns_nullability_and_types() -> None:
    table = Job.__table__
    assert table.c.range_end.nullable is True  # NULL = бесконечный диапазон
    for name in ("name", "range_start", "status", "chunk_size", "limits"):
        assert table.c[name].nullable is False, name
    for name in ("started_at", "finished_at"):
        assert table.c[name].nullable is True
        assert table.c[name].type.timezone is True
    assert isinstance(table.c.limits.type, JSONB)


def test_job_status_is_varchar_with_check_over_enum_values() -> None:
    sql = ddl(Job)
    assert "status VARCHAR(32) DEFAULT 'created' NOT NULL" in sql
    for status in JobStatus:
        assert f"'{status.value}'" in sql
    assert "ENUM" not in sql  # не нативный ENUM Postgres


def test_job_python_defaults() -> None:
    table = Job.__table__
    assert table.c.status.default.arg == JobStatus.CREATED
    assert table.c.chunk_size.default.arg == 1000
    assert table.c.limits.default is not None


def test_job_constraint_and_index_names() -> None:
    table = Job.__table__
    names = {c.name for c in table.constraints if isinstance(c, CheckConstraint)}
    assert {
        "ck_jobs_range_start_nonnegative",
        "ck_jobs_range_order",
        "ck_jobs_chunk_size_positive",
        "ck_jobs_job_status",
    } <= names
    assert "ix_jobs_status" in {i.name for i in table.indexes}


def test_job_range_checks_text() -> None:
    sql = ddl(Job)
    assert "CHECK (range_end IS NULL OR range_end >= range_start)" in sql
    assert "CHECK (chunk_size > 0)" in sql


def test_job_worker_foreign_keys_cascade() -> None:
    table = JobWorker.__table__
    fks = {fk.parent.name: fk for fk in table.foreign_keys}
    assert fks["job_id"].target_fullname == "jobs.id"
    assert fks["worker_id"].target_fullname == "workers.id"
    assert all(fk.ondelete == "CASCADE" for fk in fks.values())
    assert any(isinstance(c, ForeignKeyConstraint) for c in table.constraints)


def test_job_worker_unique_pair_index_and_threads_check() -> None:
    table = JobWorker.__table__
    uniques = [c for c in table.constraints if isinstance(c, UniqueConstraint)]
    assert [(c.name, [col.name for col in c.columns]) for c in uniques] == [
        ("uq_job_workers_job_id_worker_id", ["job_id", "worker_id"])
    ]
    indexes: set[Index] = table.indexes
    assert "ix_job_workers_worker_id" in {i.name for i in indexes}
    assert table.c.threads.nullable is True
    assert "ck_job_workers_threads_positive" in {c.name for c in table.constraints}
