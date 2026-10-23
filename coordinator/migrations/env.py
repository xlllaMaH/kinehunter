"""Окружение Alembic: URL берётся из настроек координатора, схема из моделей."""

import asyncio
from logging.config import fileConfig

from alembic import context
from coordinator.config import get_settings
from coordinator.db.models import Base
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

config = context.config

if config.config_file_name is not None:
    # False: иначе логгеры приложения, созданные до миграции, окажутся выключенными
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def get_url() -> str:
    # URL содержит пароль, поэтому в alembic.ini его нет: только DATABASE_URL из окружения
    return get_settings().database_url.get_secret_value()


def run_migrations_offline() -> None:
    """Режим --sql: выводит SQL без подключения к базе."""
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    # NullPool: миграция одноразовая, пул соединений после неё не нужен
    connectable = create_async_engine(get_url(), poolclass=pool.NullPool)

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
