from coordinator.db.models import Base, RangeChunk
from shared.statuses import ChunkStatus
from sqlalchemy import CheckConstraint
from sqlalchemy.dialects import postgresql


def check_sql() -> dict[str, str]:
    """Тексты CHECK-ограничений таблицы в диалекте Postgres (литералы подставлены)."""
    return {
        c.name: str(
            c.sqltext.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        for c in RangeChunk.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name
    }


def test_table_is_registered() -> None:
    assert "range_chunks" in Base.metadata.tables


def test_columns_and_nullability() -> None:
    table = RangeChunk.__table__
    for name in ("job_id", "start", "end", "next_id", "status", "attempt"):
        assert table.c[name].nullable is False, name
    assert table.c.leased_by.nullable is True
    assert table.c.lease_expires_at.nullable is True
    assert table.c.lease_expires_at.type.timezone is True


def test_python_defaults() -> None:
    table = RangeChunk.__table__
    assert table.c.status.default.arg == ChunkStatus.PENDING
    assert table.c.attempt.default.arg == 0


def test_check_constraint_names() -> None:
    assert set(check_sql()) == {
        "ck_range_chunks_start_nonnegative",
        "ck_range_chunks_range_order",
        "ck_range_chunks_next_id_in_range",
        "ck_range_chunks_attempt_nonnegative",
        "ck_range_chunks_lease_has_owner_and_deadline",
        "ck_range_chunks_chunk_status",
    }


def test_end_is_quoted_as_reserved_word() -> None:
    sql = check_sql()
    assert sql["ck_range_chunks_range_order"] == 'start <= "end"'
    assert sql["ck_range_chunks_next_id_in_range"] == 'next_id >= start AND next_id <= "end" + 1'


def test_lease_check_requires_owner_and_deadline_for_leased_status() -> None:
    text = check_sql()["ck_range_chunks_lease_has_owner_and_deadline"]
    assert "status != 'leased'" in text
    assert "leased_by IS NOT NULL" in text
    assert "lease_expires_at IS NOT NULL" in text


def test_status_check_lists_chunk_statuses() -> None:
    text = check_sql()["ck_range_chunks_chunk_status"]
    for status in ChunkStatus:
        assert f"'{status.value}'" in text


def test_foreign_keys() -> None:
    fks = {fk.parent.name: fk for fk in RangeChunk.__table__.foreign_keys}
    assert (fks["job_id"].target_fullname, fks["job_id"].ondelete) == ("jobs.id", "CASCADE")
    assert (fks["leased_by"].target_fullname, fks["leased_by"].ondelete) == (
        "workers.id",
        "SET NULL",
    )
