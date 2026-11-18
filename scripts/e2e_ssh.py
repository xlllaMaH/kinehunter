"""Приёмка этапа 9: деплой агентов на демо-хосты host-01..03 и работа на них (9.16).

Запускается внутри контейнера координатора (`make e2e-ssh`): только оттуда видны хосты по сети
compose, а база, ключ шифрования и пакет агента уже настроены. Скрипт идёт через сервисный слой
координатора (как e2e_mvp2), без входа пользователя в API. Ключ входа на хосты лежит в
`/tmp/e2e_key` (кладёт make).

Что проверяется:
1. сервер без подтверждённого отпечатка не разворачивается;
2. отпечаток подтверждается, проверка находит Python, systemd, sudo;
3. деплой на три хоста: агенты регистрируются и присылают heartbeat, служба активна;
4. задание на моке, привязанное ТОЛЬКО к новым агентам, проходит целиком (настоящие агенты стенда
   блоков не получают);
5. обновление уже установленного агента проходит и оставляет его работающим;
6. подменённый отпечаток хоста блокирует подключение;
7. уборка: службы остановлены, агенты и серверы удалены (с `--keep` остаются).
"""

import argparse
import asyncio
import json
import logging
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import asyncssh
from coordinator.config import get_settings
from coordinator.db.models import Server
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.enums import ServerAuthType, ServerStatus
from coordinator.domain.ranges import IdRange
from coordinator.services import servers as service
from coordinator.services.jobs import WorkerAssignment, create_job
from coordinator.ssh import client
from sqlalchemy import select, text

logger = logging.getLogger("e2e_ssh")

KEY_PATH = Path("/tmp/e2e_key")  # noqa: S108 (внутри одноразового контейнера координатора)
HOSTS = ("host-01", "host-02", "host-03")
PREFIX = "ssh-demo"
# агенты на демо-хостах ходят на мок напрямую, а не на настоящий сайт
AGENT_SETTINGS = {
    "TARGET_BASE_URL": "http://mock-origin:8001",
    "ALLOWED_TARGET_HOSTS": "mock-origin",
}
ID_RANGE = (0, 299)
JOB_NAME = "e2e ssh"
MOCK_HEALTH = "http://mock-origin:8001/_health"


def name_of(host: str) -> str:
    return f"{PREFIX}-{host.split('-')[1]}"


async def poll(check: Any, within_s: float, every_s: float = 1.5) -> bool:
    deadline = time.monotonic() + within_s
    while time.monotonic() < deadline:
        if await check():
            return True
        await asyncio.sleep(every_s)
    return False


class Acceptance:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.engine = create_engine(self.settings.database_url.get_secret_value())
        self.factory = create_session_factory(self.engine)
        self.problems: list[str] = []
        self.box = service.credentials_box(self.settings)

    def expect(self, ok: bool, message: str) -> bool:
        logger.info("   %s %s", "ok  " if ok else "FAIL", message)
        if not ok:
            self.problems.append(message)
        return ok

    async def server(self, host: str) -> Server:
        async with self.factory() as session:
            row = await session.scalar(select(Server).where(Server.name == name_of(host)))
            assert row is not None
            return row

    async def scalar(self, query: str, **params: object) -> Any:
        async with self.factory() as session:
            return (await session.execute(text(query), params)).scalar()

    # --- шаги ---------------------------------------------------------------------------

    async def cleanup_previous(self) -> None:
        """Остатки прошлого прогона: серверы, агенты и задания с нашими именами."""
        async with self.factory() as session, session.begin():
            # задание уходит первым: его блоки с арендой нельзя оставить без агента
            await session.execute(text("DELETE FROM jobs WHERE name = :n"), {"n": JOB_NAME})
            await session.execute(
                text("DELETE FROM servers WHERE name LIKE :p"), {"p": f"{PREFIX}-%"}
            )
            await session.execute(
                text("DELETE FROM workers WHERE name LIKE :p"), {"p": f"{PREFIX}-%"}
            )

    async def mock_is_up(self) -> bool:
        def probe() -> bool:
            try:
                with urllib.request.urlopen(MOCK_HEALTH, timeout=5) as response:  # noqa: S310
                    return int(response.status) == 200
            except OSError:
                return False

        up = await asyncio.to_thread(probe)
        self.expect(up, "мок (mock-origin) отвечает: без него агентам нечего проверять")
        return up

    async def add_servers(self) -> None:
        logger.info("== добавление серверов")
        key = await asyncio.to_thread(KEY_PATH.read_text)
        async with self.factory() as session, session.begin():
            for host in HOSTS:
                session.add(
                    Server(
                        name=name_of(host),
                        host=host,
                        port=22,
                        ssh_user="deploy",
                        auth_type=ServerAuthType.KEY,
                        secret_enc=self.box.encrypt({"private_key": key}),
                        threads=8,
                        agent_settings=service.validate_agent_settings(AGENT_SETTINGS),
                    )
                )
        for host in HOSTS:
            server = await self.server(host)
            self.expect(
                server.secret_enc != key and "OPENSSH" not in server.secret_enc,
                f"{host}: ключ в БД зашифрован",
            )

    async def unconfirmed_is_refused(self) -> None:
        logger.info("== без подтверждённого отпечатка деплоя нет")
        server = await self.server(HOSTS[0])
        try:
            await service.begin_deploy(self.factory, self.settings, server.id)
        except service.ServerFlowError as exc:
            self.expect(exc.code == "host_key_unconfirmed", f"отказ: {exc.code}")
        else:
            self.expect(False, "деплой без подтверждения не должен был начаться")

    async def check_and_trust(self) -> None:
        logger.info("== проверка и подтверждение отпечатков")
        fingerprints: dict[str, str] = {}
        for host in HOSTS:
            async with self.factory() as session, session.begin():
                server = await session.scalar(select(Server).where(Server.name == name_of(host)))
                assert server is not None
                await service.check_server(session, server, self.box)
                shown = server.pending_fingerprint
                self.expect(
                    shown is not None and server.status is ServerStatus.NEW,
                    f"{host}: показан отпечаток {shown}",
                )
                service.trust_host_key(server, shown or "")
                fingerprints[host] = shown or ""
        self.expect(len(set(fingerprints.values())) == 3, "у трёх хостов разные отпечатки")
        for host in HOSTS:
            async with self.factory() as session, session.begin():
                server = await session.scalar(select(Server).where(Server.name == name_of(host)))
                assert server is not None
                await service.check_server(session, server, self.box)
                info = server.check_info or {}
                self.expect(
                    server.status is ServerStatus.CHECKED and not info.get("problems"),
                    f"{host}: проверен ({info.get('python')}, systemd {info.get('systemd')})",
                )

    async def deploy_all(self, label: str) -> None:
        logger.info("== %s", label)
        servers = [await self.server(h) for h in HOSTS]
        for server in servers:
            await service.begin_deploy(self.factory, self.settings, server.id)
        await asyncio.gather(
            *(service.run_deploy(self.factory, self.settings, s.id) for s in servers)
        )
        for host in HOSTS:
            server = await self.server(host)
            self.expect(
                server.status is ServerStatus.DEPLOYED,
                f"{host}: {server.status.value}"
                + (f" ({server.last_error})" if server.last_error else ""),
            )
            if server.status is ServerStatus.DEPLOYED:
                self.expect(
                    server.agent_version is not None and server.worker_id is not None,
                    f"{host}: агент {server.agent_version} зарегистрирован",
                )

    async def agents_are_alive(self) -> None:
        logger.info("== агенты работают как службы")
        for host in HOSTS:
            server = await self.server(host)
            target = service.target_of(server, self.box)
            async with await client.connect(target, server.host_key) as conn:
                active = await client.run(conn, "sudo -n systemctl is-active vd-agent")
                owner = await client.run(conn, "ps -o user= -C python | sort -u | head -3")
                perms = await client.run(conn, "sudo -n stat -c '%a %U' /etc/vd-agent/agent.env")
                self.expect(active.stdout.strip() == "active", f"{host}: служба active")
                self.expect(
                    "vd-agent" in owner.stdout and "root" not in owner.stdout.split(),
                    f"{host}: агент не от root ({owner.stdout.split()})",
                )
                self.expect(
                    perms.stdout.strip() == "600 root",
                    f"{host}: файл настроек {perms.stdout.strip()}",
                )

    async def run_job(self) -> None:
        logger.info("== задание на новых агентах")
        ids = [
            await self.scalar("SELECT id FROM workers WHERE name = :n", n=name_of(h)) for h in HOSTS
        ]
        async with self.factory() as session, session.begin():
            job, chunks = await create_job(
                session,
                IdRange(*ID_RANGE),
                name=JOB_NAME,
                chunk_size=50,
                workers=[WorkerAssignment(worker_id=i) for i in ids],
                first_chunks=10,
                autostart=True,
            )
            job_id = job.id
        logger.info("   задание %d: %d блоков, агенты %s", job_id, chunks, ids)

        async def chunks_done() -> bool:
            open_chunks = await self.scalar(
                "SELECT count(*) FROM range_chunks WHERE job_id = :j AND status <> 'done'", j=job_id
            )
            return open_chunks == 0

        async def a_file_arrived() -> bool:
            files = await self.scalar(
                "SELECT count(*) FROM items WHERE job_id = :j AND status = 'completed'", j=job_id
            )
            return bool(files)

        # Проверка id быстрая, а файлы качаются медленно: общий лимит запросов делится между всеми
        # агентами онлайн и на файлы приходится лишь доля. Достаточно, чтобы все id были проверены
        # и хотя бы один файл дошёл до конца (остальные докачаются сами).
        self.expect(await poll(chunks_done, 180), "все блоки задания обработаны")
        self.expect(await poll(a_file_arrived, 420), "хотя бы один файл скачан до конца")
        processed = await self.scalar("SELECT count(*) FROM items WHERE job_id = :j", j=job_id)
        found = await self.scalar(
            "SELECT count(*) FROM items WHERE job_id = :j AND status = 'completed'", j=job_id
        )
        self.expect(processed == ID_RANGE[1] - ID_RANGE[0] + 1, f"обработано {processed} id")
        logger.info("   скачано файлов к этому моменту: %s", found)
        if self.settings.agent_s3 is not None:
            # заливка включена (make up-storage): файлы агентов с серверов должны быть в хранилище

            async def an_upload_arrived() -> bool:
                uploaded = await self.scalar(
                    "SELECT count(f.uploaded_at) FROM files f "
                    "JOIN downloads d ON d.id = f.download_id "
                    "JOIN items i ON i.id = d.item_id WHERE i.job_id = :j",
                    j=job_id,
                )
                return bool(uploaded)

            self.expect(
                await poll(an_upload_arrived, 120),
                "скачанное агентом на сервере видео залито в хранилище (S3)",
            )
        by_worker = await self.scalar(
            "SELECT count(DISTINCT w.name) FROM range_chunks c "
            "JOIN workers w ON w.id = c.leased_by "
            "WHERE c.job_id = :j",
            j=job_id,
        )
        outsiders = await self.scalar(
            "SELECT count(*) FROM downloads d JOIN items i ON i.id = d.item_id "
            "JOIN workers w ON w.id = d.worker_id "
            "WHERE i.job_id = :j AND w.name NOT LIKE :p",
            j=job_id,
            p=f"{PREFIX}-%",
        )
        self.expect(outsiders == 0, "настоящие агенты стенда в задании не участвовали")
        logger.info("   блоки выдавались %s агентам (из трёх)", by_worker)

    async def tampered_fingerprint(self) -> None:
        logger.info("== подменённый отпечаток блокирует подключение")
        server = await self.server(HOSTS[2])
        async with self.factory() as session, session.begin():
            row = await session.get(Server, server.id)
            assert row is not None
            other = asyncssh.generate_private_key("ssh-ed25519")  # будто пин сделан с другого хоста
            row.host_key = other.export_public_key().decode().strip()
            row.host_key_fingerprint = other.get_fingerprint("sha256")
        async with self.factory() as session, session.begin():
            row = await session.get(Server, server.id)
            assert row is not None
            await service.check_server(session, row, self.box)
            self.expect(
                row.status in (ServerStatus.FAILED, ServerStatus.DEPLOYED)
                and "changed" in (row.last_error or "")
                and row.pending_fingerprint is not None,
                f"отказ с объяснением: {row.last_error}",
            )
        try:
            await service.begin_deploy(self.factory, self.settings, server.id)
            # деплой стартовал: он должен упасть на проверке отпечатка
            await service.run_deploy(self.factory, self.settings, server.id)
            after = await self.server(HOSTS[2])
            self.expect(
                after.status is ServerStatus.FAILED,
                f"деплой на подменённый хост упал: {after.last_error}",
            )
        except service.ServerFlowError as exc:
            self.expect(True, f"деплой не начался: {exc.code}")

    async def teardown(self, keep: bool) -> None:
        if keep:
            logger.info("== оставляю серверы и агентов (--keep)")
            return
        logger.info("== уборка")
        for host in HOSTS:
            server = await self.server(host)
            try:
                target = service.target_of(server, self.box)
                key = server.host_key
                async with await client.connect(target, key) as conn:
                    await client.run(conn, "sudo -n systemctl disable --now vd-agent")
            except Exception as exc:  # хост мог быть испорчен проверкой подмены
                logger.info("   %s: не удалось остановить службу (%s)", host, type(exc).__name__)
        await self.cleanup_previous()

    async def run(self, keep: bool) -> int:
        try:
            await self.cleanup_previous()
            if not await self.mock_is_up():
                return 1
            await self.add_servers()
            await self.unconfirmed_is_refused()
            await self.check_and_trust()
            await self.deploy_all("деплой на три хоста")
            await self.agents_are_alive()
            await self.run_job()
            await self.deploy_all("обновление уже установленных агентов")
            await self.agents_are_alive()
            await self.tampered_fingerprint()
        except Exception as exc:
            self.problems.append(f"crashed: {type(exc).__name__}: {exc}")
            logger.exception("прогон упал")
        finally:
            await self.teardown(keep)
            await self.engine.dispose()
        sys.stdout.write(
            json.dumps(
                {"ok": not self.problems, "problems": self.problems}, ensure_ascii=False, indent=2
            )
            + "\n"
        )
        return 0 if not self.problems else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--keep", action="store_true", help="не убирать серверы и агентов после прогона"
    )
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("asyncssh").setLevel(logging.WARNING)
    sys.exit(asyncio.run(Acceptance().run(parser.parse_args().keep)))
