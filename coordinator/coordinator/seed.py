"""Начальные данные: роли, пользователь admin и агенты из stand.yaml.

Запуск: `make seed`. Скрипт идемпотентный: повторный запуск ничего не дублирует и не меняет
пароль уже созданного admin. На сервере (`make seed-server`) STAND_FILE=none: только роли и admin,
агенты приходят сами по SSH-деплою.
"""

import asyncio
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml
from argon2 import PasswordHasher
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coordinator.config import get_settings
from coordinator.db.models import Role, User, UserRole, Worker
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.enums import RoleName

logger = logging.getLogger(__name__)

ADMIN_USERNAME = "admin"
MIN_PASSWORD_LENGTH = 8
PLACEHOLDER_PASSWORD = "change-me"  # значение из .env.example
NO_STAND_FILE = "none"  # STAND_FILE=none: без агентов из stand.yaml (сервер, этап 12)


class SeedError(Exception):
    """Исходные данные для seed неверны: сообщение безопасно показывать пользователю."""


@dataclass(frozen=True)
class WorkerSpec:
    name: str
    threads: int


def read_admin_password(env: Mapping[str, str] | None = None) -> str:
    """Пароль admin из ADMIN_PASSWORD или из файла ADMIN_PASSWORD_FILE (Docker secret)."""
    source = os.environ if env is None else env
    path = source.get("ADMIN_PASSWORD_FILE")
    if path:
        try:
            password = Path(path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SeedError(f"cannot read ADMIN_PASSWORD_FILE: {type(exc).__name__}") from exc
    else:
        password = source.get("ADMIN_PASSWORD", "")
    if not password:
        raise SeedError("set ADMIN_PASSWORD (or ADMIN_PASSWORD_FILE) in .env")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SeedError(f"admin password must be at least {MIN_PASSWORD_LENGTH} characters")
    return password


def load_workers(path: Path) -> list[WorkerSpec]:
    """Агенты из stand.yaml: имя и число потоков, остальное читает compose."""
    if str(path) == NO_STAND_FILE:
        return []
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SeedError(f"cannot read {path}: {type(exc).__name__}") from exc
    entries = data.get("workers") if isinstance(data, dict) else None
    if not entries or not isinstance(entries, list):
        raise SeedError(f"{path} has no workers list")
    workers: list[WorkerSpec] = []
    for entry in entries:
        name, threads = entry.get("name"), entry.get("threads")
        if not isinstance(name, str) or not name.strip():
            raise SeedError("every worker needs a non-empty name")
        if not isinstance(threads, int) or isinstance(threads, bool) or threads <= 0:
            raise SeedError(f"worker {name}: threads must be a positive integer")
        workers.append(WorkerSpec(name=name.strip(), threads=threads))
    names = [w.name for w in workers]
    if len(set(names)) != len(names):
        raise SeedError("worker names in stand file must be unique")
    return workers


async def seed_roles(session: AsyncSession) -> None:
    stmt = insert(Role).values([{"name": role} for role in RoleName])
    await session.execute(stmt.on_conflict_do_nothing(index_elements=["name"]))


async def seed_admin(session: AsyncSession, password: str) -> bool:
    """Создаёт admin с ролью admin. Существующего пользователя не трогает. True, если создан."""
    existing = await session.scalar(select(User.id).where(User.username == ADMIN_USERNAME))
    if existing is not None:
        user_id, created = existing, False
    else:
        # хешируем только когда пользователь нужен: argon2 намеренно медленный
        user_id = await session.scalar(
            insert(User)
            .values(username=ADMIN_USERNAME, password_hash=PasswordHasher().hash(password))
            .returning(User.id)
        )
        created = True
    role_id = await session.scalar(select(Role.id).where(Role.name == RoleName.ADMIN))
    link = insert(UserRole).values(user_id=user_id, role_id=role_id)
    await session.execute(link.on_conflict_do_nothing(constraint="uq_user_roles_user_id_role_id"))
    return created


async def seed_workers(session: AsyncSession, workers: list[WorkerSpec]) -> None:
    """Агенты из stand.yaml. Число потоков обновляется, статус и токен не трогаются."""
    if not workers:
        return
    stmt = insert(Worker).values([{"name": w.name, "threads": w.threads} for w in workers])
    await session.execute(
        stmt.on_conflict_do_update(index_elements=["name"], set_={"threads": stmt.excluded.threads})
    )


async def run_seed(session: AsyncSession, *, password: str, workers: list[WorkerSpec]) -> bool:
    await seed_roles(session)
    created = await seed_admin(session, password)
    await seed_workers(session, workers)
    return created


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        password = read_admin_password()
        workers = load_workers(Path(os.environ.get("STAND_FILE", "stand.yaml")))
    except SeedError as exc:
        raise SystemExit(f"seed: {exc}") from exc
    if password == PLACEHOLDER_PASSWORD:
        logger.warning("seed: ADMIN_PASSWORD is the placeholder, change it before real use")

    engine = create_engine(get_settings().database_url.get_secret_value())
    try:
        async with create_session_factory(engine)() as session, session.begin():
            created = await run_seed(session, password=password, workers=workers)
    finally:
        await engine.dispose()
    logger.info(
        "seed: roles ok, admin %s, workers: %s",
        "created" if created else "kept",
        ", ".join(f"{w.name}={w.threads}" for w in workers),
    )


if __name__ == "__main__":
    asyncio.run(main())
