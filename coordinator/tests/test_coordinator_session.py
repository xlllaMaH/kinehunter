from coordinator.db.session import create_engine, create_session_factory
from sqlalchemy.ext.asyncio import AsyncSession

URL = "postgresql+asyncpg://user:s3cret-pass@localhost:5432/db"


async def test_engine_uses_asyncpg_and_pre_ping() -> None:
    engine = create_engine(URL)
    try:
        assert engine.url.drivername == "postgresql+asyncpg"
        assert engine.pool._pre_ping is True  # type: ignore[attr-defined]
    finally:
        await engine.dispose()


async def test_engine_creation_does_not_connect() -> None:
    # хоста нет, но create_engine не должен ходить в сеть: подключение ленивое
    engine = create_engine("postgresql+asyncpg://u:p@nonexistent.invalid:5432/db")
    await engine.dispose()


async def test_session_factory_builds_sessions_that_survive_commit() -> None:
    engine = create_engine(URL)
    try:
        factory = create_session_factory(engine)
        async with factory() as session:
            assert isinstance(session, AsyncSession)
            assert session.sync_session.expire_on_commit is False
    finally:
        await engine.dispose()


async def test_engine_repr_hides_password() -> None:
    engine = create_engine(URL)
    try:
        assert "s3cret-pass" not in repr(engine)
    finally:
        await engine.dispose()
