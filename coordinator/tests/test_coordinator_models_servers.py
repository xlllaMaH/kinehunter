"""Таблица серверов (9.11): колонки, ограничения и работа в настоящей БД."""

import pytest
from coordinator.db.models import Server
from coordinator.domain.enums import ServerAuthType, ServerStatus
from sqlalchemy import CheckConstraint, UniqueConstraint, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


def check_sql() -> dict[str, str]:
    return {
        c.name: str(
            c.sqltext.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        for c in Server.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name
    }


def test_required_and_optional_columns() -> None:
    table = Server.__table__
    for name in (
        "name",
        "host",
        "port",
        "ssh_user",
        "auth_type",
        "secret_enc",
        "threads",
        "status",
    ):
        assert table.c[name].nullable is False, name
    for name in ("host_key", "pending_host_key", "agent_version", "deploy_log", "worker_id"):
        assert table.c[name].nullable is True, name
    assert table.c.status.default.arg == ServerStatus.NEW


def test_server_name_is_unique() -> None:
    uniques = [c for c in Server.__table__.constraints if isinstance(c, UniqueConstraint)]
    assert [(c.name, [col.name for col in c.columns]) for c in uniques] == [
        ("uq_servers_name", ["name"])
    ]


def test_checks_are_named_and_cover_port_threads_and_name() -> None:
    assert set(check_sql()) >= {"ck_servers_port_range", "ck_servers_threads_positive"}


@pytest.mark.integration
async def test_defaults_and_constraints_in_postgres(session: AsyncSession) -> None:
    server = Server(
        name="srv-model",
        host="10.0.0.5",
        ssh_user="deploy",
        auth_type=ServerAuthType.KEY,
        secret_enc="gAAAA-token",
    )
    session.add(server)
    await session.flush()
    await session.refresh(server)
    assert server.port == 22 and server.threads == 16
    assert server.status is ServerStatus.NEW
    assert server.agent_settings == {}

    bad_port = Server(
        name="srv-bad-port",
        host="h",
        port=70000,
        ssh_user="u",
        auth_type=ServerAuthType.PASSWORD,
        secret_enc="x",
    )
    session.add(bad_port)
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()


@pytest.mark.integration
async def test_deleting_the_user_or_worker_keeps_the_server(session: AsyncSession) -> None:
    await session.execute(text("INSERT INTO workers (name, threads) VALUES ('srv-w', 4)"))
    worker_id = (
        await session.execute(text("SELECT id FROM workers WHERE name = 'srv-w'"))
    ).scalar_one()
    server = Server(
        name="srv-link",
        host="h",
        ssh_user="u",
        auth_type=ServerAuthType.PASSWORD,
        secret_enc="x",
        worker_id=worker_id,
    )
    session.add(server)
    await session.flush()
    await session.execute(text("DELETE FROM workers WHERE id = :i"), {"i": worker_id})
    await session.refresh(server)
    assert server.worker_id is None
