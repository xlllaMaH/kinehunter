from coordinator.db.models import Base, Download, File
from shared.statuses import DownloadStatus
from sqlalchemy import BigInteger, CheckConstraint, String, Text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex


def check_sql(model: type[Download] | type[File]) -> dict[str, str]:
    return {
        c.name: str(
            c.sqltext.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        for c in model.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name
    }


def test_tables_are_registered() -> None:
    assert {"downloads", "files"} <= set(Base.metadata.tables)


def test_download_columns_and_defaults() -> None:
    table = Download.__table__
    for name in ("item_id", "status", "bytes_done"):
        assert table.c[name].nullable is False, name
    assert table.c.worker_id.nullable is True
    assert table.c.status.default.arg == DownloadStatus.DOWNLOADING
    assert table.c.bytes_done.default.arg == 0
    assert isinstance(table.c.bytes_done.type, BigInteger)


def test_download_checks() -> None:
    sql = check_sql(Download)
    assert set(sql) == {
        "ck_downloads_bytes_done_nonnegative",
        "ck_downloads_download_status",
    }
    for status in DownloadStatus:
        assert f"'{status.value}'" in sql["ck_downloads_download_status"]


def test_only_one_active_download_per_item() -> None:
    (index,) = [i for i in Download.__table__.indexes if i.unique]
    assert index.name == "uq_downloads_item_id_active"
    assert [c.name for c in index.columns] == ["item_id"]
    ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
    assert ddl.endswith("WHERE status = 'downloading'")


def test_download_foreign_keys() -> None:
    fks = {fk.parent.name: fk for fk in Download.__table__.foreign_keys}
    assert (fks["item_id"].target_fullname, fks["item_id"].ondelete) == ("items.id", "CASCADE")
    assert (fks["worker_id"].target_fullname, fks["worker_id"].ondelete) == (
        "workers.id",
        "SET NULL",
    )


def test_file_columns() -> None:
    table = File.__table__
    for name in ("download_id", "path", "size", "sha256"):
        assert table.c[name].nullable is False, name
    assert table.c.worker_id.nullable is True
    assert isinstance(table.c.path.type, Text)
    assert isinstance(table.c.sha256.type, String)
    assert table.c.sha256.type.length == 64


def test_file_checks() -> None:
    sql = check_sql(File)
    assert sql["ck_files_size_nonnegative"] == "size >= 0"
    assert sql["ck_files_sha256_is_lowercase_hex"] == "sha256 ~ '^[0-9a-f]{64}$'"


def test_file_foreign_keys() -> None:
    fks = {fk.parent.name: fk for fk in File.__table__.foreign_keys}
    assert (fks["download_id"].target_fullname, fks["download_id"].ondelete) == (
        "downloads.id",
        "CASCADE",
    )
    assert (fks["worker_id"].target_fullname, fks["worker_id"].ondelete) == (
        "workers.id",
        "SET NULL",
    )
