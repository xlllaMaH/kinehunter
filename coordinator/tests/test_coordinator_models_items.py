from coordinator.db.models import Base, Item, MediaMetadata
from shared.statuses import ItemStatus
from sqlalchemy import BigInteger, CheckConstraint, SmallInteger, Text, UniqueConstraint
from sqlalchemy.dialects import postgresql


def check_sql(model: type[Item] | type[MediaMetadata]) -> dict[str, str]:
    return {
        c.name: str(
            c.sqltext.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        for c in model.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name
    }


def test_tables_are_registered() -> None:
    assert {"items", "media_metadata"} <= set(Base.metadata.tables)


def test_item_columns_and_types() -> None:
    table = Item.__table__
    for name in ("job_id", "external_id", "status", "attempts"):
        assert table.c[name].nullable is False, name
    for name in ("http_status", "error"):
        assert table.c[name].nullable is True, name
    assert isinstance(table.c.external_id.type, BigInteger)
    assert isinstance(table.c.http_status.type, SmallInteger)
    assert isinstance(table.c.error.type, Text)


def test_item_python_defaults() -> None:
    table = Item.__table__
    assert table.c.status.default.arg == ItemStatus.PENDING
    assert table.c.attempts.default.arg == 0


def test_item_checks() -> None:
    sql = check_sql(Item)
    assert set(sql) == {
        "ck_items_attempts_nonnegative",
        "ck_items_http_status_range",
        "ck_items_item_status",
    }
    assert "http_status >= 100" in sql["ck_items_http_status_range"]
    assert "http_status <= 599" in sql["ck_items_http_status_range"]
    for status in ItemStatus:
        assert f"'{status.value}'" in sql["ck_items_item_status"]


def test_item_job_foreign_key_cascades() -> None:
    (fk,) = Item.__table__.foreign_keys
    assert (fk.target_fullname, fk.ondelete) == ("jobs.id", "CASCADE")


def test_media_metadata_columns() -> None:
    table = MediaMetadata.__table__
    for name in ("item_id", "page_url"):
        assert table.c[name].nullable is False, name
    for name in ("title", "file_url", "mime", "size"):
        assert table.c[name].nullable is True, name  # у страницы без ссылки файла нет
    assert isinstance(table.c.title.type, Text)  # названия бывают длиннее 300 символов
    assert isinstance(table.c.size.type, BigInteger)


def test_media_metadata_is_one_to_one_with_item() -> None:
    table = MediaMetadata.__table__
    uniques = [c for c in table.constraints if isinstance(c, UniqueConstraint)]
    assert [(c.name, [col.name for col in c.columns]) for c in uniques] == [
        ("uq_media_metadata_item_id", ["item_id"])
    ]
    (fk,) = table.foreign_keys
    assert (fk.target_fullname, fk.ondelete) == ("items.id", "CASCADE")


def test_media_metadata_size_check() -> None:
    assert check_sql(MediaMetadata) == {"ck_media_metadata_size_nonnegative": "size >= 0"}
