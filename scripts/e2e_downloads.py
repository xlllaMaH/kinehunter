"""Приёмка страницы «Загрузки» (11.12): задание на моке, заливка в Garage, поиск и просмотр.

Запускается внутри контейнера координатора (`make e2e-downloads`): оттуда видны мок, Garage и
nginx по сети compose, а база и ключи уже настроены. Нужен стенд `make up-storage` (мок, Garage,
агенты с заливкой). Скрипт идёт через сервисный слой координатора, без входа пользователя в API.

Что проверяется:
1. хранилище настроено, мок отвечает;
2. задание 0–999 проходит целиком, найденные видео скачаны;
3. каждое скачанное видео залито в Garage и отмечено в базе (`s3_key`, `uploaded_at`);
4. байты объекта в хранилище совпадают с эталоном мока (размер и sha256), а у настоящих роликов
   это mp4 (заголовок `ftyp`);
5. в бакете ровно по два объекта на видео (видео и metadata.json), дублей нет;
6. каталог (`db/repo/media.py`) возвращает все видео, ищет по названию и по id;
7. ссылка на просмотр работает через nginx: относительный `/s3/...`, ответ 206 на Range и 403
   на подменённый путь.
"""

import asyncio
import hashlib
import json
import logging
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from coordinator.config import get_settings
from coordinator.db.repo import media as media_repo
from coordinator.db.session import create_engine, create_session_factory
from coordinator.domain.ranges import IdRange
from coordinator.services.jobs import create_job
from shared.s3 import presign_get, sign_headers
from sqlalchemy import text

logger = logging.getLogger("e2e_downloads")

MOCK = "http://mock-origin:8001"
GARAGE = "http://garage:3900"
PROXY = "https://proxy:8443"
CA_FILE = "/certs/agent-ca.crt"
JPEG_MAGIC = bytes([0xFF, 0xD8, 0xFF])
RANGE = (0, 999)
TIMEOUT_S = 900.0
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
TLS = ssl.create_default_context(cafile=CA_FILE)


def get(
    url: str, headers: dict[str, str] | None = None, *, tls: bool = False
) -> tuple[int, bytes, Any]:
    request = urllib.request.Request(url, headers=headers or {})  # noqa: S310 (адреса нашего стенда)
    try:
        if tls:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=TLS)
            )
        else:
            opener = OPENER
        with opener.open(request, timeout=60) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers


def emit(result: dict[str, Any]) -> None:
    print(json.dumps(result, ensure_ascii=False))  # noqa: T201


async def wait_for(check: Any, what: str) -> None:
    deadline = time.monotonic() + TIMEOUT_S
    while time.monotonic() < deadline:
        if await check():
            return
        await asyncio.sleep(3)
    raise TimeoutError(f"timed out waiting for: {what}")


async def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = get_settings()
    problems: list[str] = []
    cfg = settings.s3
    if cfg is None:
        emit({"ok": False, "problems": ["S3 is not configured in the coordinator"]})
        return 1
    if get(f"{MOCK}/_health")[0] != 200:
        emit({"ok": False, "problems": ["the mock is not reachable"]})
        return 1

    engine = create_engine(settings.database_url.get_secret_value())
    factory = create_session_factory(engine)
    try:
        async with factory() as session, session.begin():
            job, chunks = await create_job(
                session,
                IdRange(*RANGE),
                chunk_size=100,
                name="e2e downloads",
                autostart=True,
            )
            job_id = job.id
        logger.info("job %d: %d chunks, waiting for the checks and downloads", job_id, chunks)

        async def finished() -> bool:
            async with factory() as session:
                open_chunks = await session.scalar(
                    text("SELECT count(*) FROM range_chunks WHERE job_id=:j AND status<>'done'"),
                    {"j": job_id},
                )
                unfinished = await session.scalar(
                    text(
                        "SELECT count(*) FROM items WHERE job_id=:j AND status IN "
                        "('found','download_queued','downloading')"
                    ),
                    {"j": job_id},
                )
            return open_chunks == 0 and unfinished == 0

        await wait_for(finished, "the job to finish")

        async def uploaded() -> bool:
            async with factory() as session:
                row = (
                    await session.execute(
                        text(
                            "SELECT count(*), count(f.uploaded_at) FROM files f "
                            "JOIN downloads d ON d.id=f.download_id "
                            "JOIN items i ON i.id=d.item_id WHERE i.job_id=:j"
                        ),
                        {"j": job_id},
                    )
                ).one()
            logger.info("files %d, uploaded %d", row[0], row[1])
            return row[0] > 0 and row[0] == row[1]

        await wait_for(uploaded, "all files to be uploaded to S3")

        async with factory() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT i.external_id, f.size, f.sha256, f.s3_key, f.uploaded_at, "
                        "mm.title "
                        "FROM files f JOIN downloads d ON d.id=f.download_id "
                        "JOIN items i ON i.id=d.item_id "
                        "LEFT JOIN media_metadata mm ON mm.item_id=i.id WHERE i.job_id=:j "
                        "ORDER BY i.external_id"
                    ),
                    {"j": job_id},
                )
            ).all()
        logger.info("%d videos are in the database as uploaded", len(rows))
        if not rows:
            problems.append("no downloaded videos")

        # Ключ превью у видео: одно видео бывает скачано в нескольких заданиях (в том числе агентом
        # без ffmpeg или старой версии), и превью записано хотя бы у одной из этих записей
        async with factory() as session:
            thumb_of = {
                r.external_id: r.thumb_key
                for r in (
                    await session.execute(
                        text(
                            "SELECT DISTINCT i.external_id, f.thumb_key FROM files f "
                            "JOIN downloads d ON d.id=f.download_id JOIN items i ON i.id=d.item_id "
                            "WHERE f.thumb_key IS NOT NULL"
                        )
                    )
                )
            }
        clips = thumbs = 0
        for row in rows:
            truth = json.loads(get(f"{MOCK}/_admin/expected/{row.external_id}")[1])
            if (row.size, row.sha256) != (truth["size"], truth["sha256"]):
                problems.append(f"{row.external_id}: the database differs from the mock's truth")
            if row.s3_key != f"{row.external_id}/video.mp4":
                problems.append(f"{row.external_id}: unexpected key {row.s3_key}")
                continue
            # объект целиком по ссылке, как её выдал бы /play (внутренний адрес, Host тот же)
            status, body, _ = get(GARAGE + presign_get(cfg, row.s3_key, expires=300))
            if status != 200 or hashlib.sha256(body).hexdigest() != truth["sha256"]:
                problems.append(f"{row.external_id}: the object in S3 does not match the mock")
            if truth.get("real_clip"):
                clips += 1
                if body[4:8] != b"ftyp":
                    problems.append(f"{row.external_id}: a real clip is not an mp4 in S3")
            # превью: оригинальный постер страницы (его отдаёт мок), байт в байт; ключ в базе хотя
            # бы у одной записи видео (одно видео бывает скачано в нескольких заданиях)
            thumb_key = thumb_of.get(row.external_id)
            if thumb_key != f"{row.external_id}/thumb.jpg":
                problems.append(f"{row.external_id}: the video has no thumbnail key")
                continue
            t_status, t_body, _ = get(GARAGE + presign_get(cfg, thumb_key, expires=300))
            p_status, poster, _ = get(f"{MOCK}/posters/{truth['uuid']}/poster.jpg")
            if t_status != 200 or p_status != 200 or t_body[:3] != JPEG_MAGIC:
                problems.append(f"{row.external_id}: the thumbnail in S3 is not a JPEG")
            elif t_body != poster:
                problems.append(f"{row.external_id}: the thumbnail is not the site's poster")
            else:
                thumbs += 1
        logger.info(
            "bytes verified: %d videos, %d real mp4 clips, %d site posters as thumbnails",
            len(rows),
            clips,
            thumbs,
        )
        if rows and clips == 0:
            problems.append("no real mp4 clips among the videos (MOCK_REAL_CLIP_RATIO is 0?)")

        # ровно два объекта на видео, без дублей
        query = {"list-type": "2", "max-keys": "1000"}
        headers = sign_headers(cfg, "GET", f"/{cfg.bucket}", query=query)
        status, body, _ = get(cfg.url(f"/{cfg.bucket}", query), headers)
        keys = re.findall(r"<Key>([^<]+)</Key>", body.decode())
        mine = {k for k in keys if int(k.split("/")[0]) <= RANGE[1]}
        # ждём все залитые видео диапазона из любых заданий: одно видео, скачанное в двух заданиях,
        # лежит в бакете одним объектом, и такие задания на стенде бывают одновременно
        async with factory() as session:
            known = (
                await session.execute(
                    text(
                        "SELECT DISTINCT i.external_id FROM files f "
                        "JOIN downloads d ON d.id=f.download_id JOIN items i ON i.id=d.item_id "
                        "WHERE f.uploaded_at IS NOT NULL AND i.external_id <= :hi"
                    ),
                    {"hi": RANGE[1]},
                )
            ).scalars()
            expected_keys = {f"{e}/{n}" for e in known for n in ("video.mp4", "metadata.json")}
            expected_keys |= set(thumb_of.values())
        if mine != expected_keys:
            problems.append(f"objects in the bucket differ: {len(mine)} vs {len(expected_keys)}")

        # каталог: все видео, поиск по названию и по id
        async with factory() as session:
            page, total = await media_repo.search(
                session, query=None, available_only=True, limit=100, offset=0
            )
            listed = {r.external_id for r in page}
            if not {r.external_id for r in rows} <= listed:
                problems.append("the catalog does not list every uploaded video")
            sample = next((r for r in rows if r.title), None)
            if sample is not None:
                needle = sample.title[:12]
                found, _ = await media_repo.search(
                    session, query=needle.upper(), available_only=True, limit=100, offset=0
                )
                if sample.external_id not in {r.external_id for r in found}:
                    problems.append(
                        "search by a part of the title (any case) did not find the video"
                    )
                by_id, _ = await media_repo.search(
                    session, query=str(sample.external_id), available_only=True, limit=10, offset=0
                )
                if sample.external_id not in {r.external_id for r in by_id}:
                    problems.append("search by id did not find the video")

        # просмотр через nginx: относительная ссылка /s3/..., Range даёт 206
        if rows:
            first = next((r for r in rows if r.size > 1000), rows[0])
            rel = "/s3" + presign_get(cfg, first.s3_key, expires=300)
            status, body, hdrs = get(PROXY + rel, {"Range": "bytes=0-99"}, tls=True)
            if (
                status != 206
                or len(body) != 100
                or not str(hdrs["Content-Range"]).startswith("bytes 0-99/")
            ):
                problems.append(f"through nginx: Range gave {status}, not 206")
            bad = rel.replace(
                f"/{first.external_id}/video.mp4", f"/{first.external_id + 1}/video.mp4", 1
            )
            if get(PROXY + bad, tls=True)[0] != 403:
                problems.append("through nginx: a tampered link was not refused")
            if get(PROXY + "/s3/videos/1/video.mp4", tls=True)[0] != 403:
                problems.append("through nginx: a link without a signature was not refused")
    finally:
        await engine.dispose()

    emit({"ok": not problems, "videos": len(rows), "problems": problems[:20]})
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
