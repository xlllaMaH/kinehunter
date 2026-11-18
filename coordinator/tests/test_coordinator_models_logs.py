from coordinator.db.models import AuditLog, Base, Event
from coordinator.domain.enums import EventLevel, OperationResult
from sqlalchemy import BigInteger, CheckConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import INET, JSONB


def check_sql(model: type[Event] | type[AuditLog]) -> dict[str, str]:
    return {
        c.name: str(
            c.sqltext.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        for c in model.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name
    }


def test_tables_are_registered() -> None:
    assert {"events", "audit_log"} <= set(Base.metadata.tables)


def test_full_schema_has_sixteen_tables() -> None:
    # 15 прежних и media (каталог видео, 11.17)
    assert len(Base.metadata.sorted_tables) == 16


def test_event_columns() -> None:
    table = Event.__table__
    for name in ("ts", "level", "operation", "result"):
        assert table.c[name].nullable is False, name
    refs = ("job_id", "worker_id", "chunk_id", "external_id")
    for name in (*refs, "error_code", "message", "details"):
        assert table.c[name].nullable is True, name
    assert table.c.ts.type.timezone is True
    assert isinstance(table.c.external_id.type, BigInteger)
    assert isinstance(table.c.details.type, JSONB)
    assert table.c.level.default.arg == EventLevel.INFO


def test_event_references_survive_deletion_of_entities() -> None:
    fks = {fk.parent.name: fk for fk in Event.__table__.foreign_keys}
    assert {n: (fk.target_fullname, fk.ondelete) for n, fk in fks.items()} == {
        "job_id": ("jobs.id", "SET NULL"),
        "worker_id": ("workers.id", "SET NULL"),
        "chunk_id": ("range_chunks.id", "SET NULL"),
    }


def test_event_level_and_result_checks() -> None:
    sql = check_sql(Event)
    assert set(sql) == {"ck_events_event_level", "ck_events_event_result"}
    for level in EventLevel:
        assert f"'{level.value}'" in sql["ck_events_event_level"]
    for result in OperationResult:
        assert f"'{result.value}'" in sql["ck_events_event_result"]


def test_audit_columns() -> None:
    table = AuditLog.__table__
    for name in ("ts", "action", "result"):
        assert table.c[name].nullable is False, name
    for name in ("user_id", "username", "target_type", "target_id", "ip", "details"):
        assert table.c[name].nullable is True, name
    assert isinstance(table.c.ip.type, INET)
    assert isinstance(table.c.details.type, JSONB)


def test_audit_keeps_username_copy_and_nulls_user_on_delete() -> None:
    (fk,) = AuditLog.__table__.foreign_keys
    assert (fk.parent.name, fk.target_fullname, fk.ondelete) == ("user_id", "users.id", "SET NULL")
    assert "username" in AuditLog.__table__.c


def test_audit_result_check() -> None:
    sql = check_sql(AuditLog)
    assert set(sql) == {"ck_audit_log_audit_result"}
    for result in OperationResult:
        assert f"'{result.value}'" in sql["ck_audit_log_audit_result"]
