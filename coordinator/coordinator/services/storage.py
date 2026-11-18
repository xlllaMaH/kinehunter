"""Удаление объектов из S3-хранилища (11.18): единственное место, где координатор пишет в Garage.

Координатор обычно только подписывает ссылки на чтение. Удалять он может, потому что у него есть
агентский ключ (чтение и запись бакета, тот же, что передаётся агентам на серверах). Запросы идут
по внутреннему адресу (`S3_ENDPOINT`), без системного прокси. Удаление идемпотентно: объекта уже
нет это не ошибка (S3 отвечает 204 и на несуществующий ключ).
"""

import asyncio
import logging
import urllib.error
import urllib.request
from collections.abc import Iterable

from shared.s3 import S3Config, sign_headers

logger = logging.getLogger("coordinator.storage")

CONCURRENCY = 8
TIMEOUT_S = 20.0
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class StorageError(Exception):
    """Хранилище не удалило объекты: недоступно или отказало. Что именно, в сообщении."""


def video_keys(external_id: int, s3_key: str, thumb_key: str | None) -> list[str]:
    """Все объекты видео: само видео, метаданные и превью (если есть)."""
    keys = [s3_key, f"{external_id}/metadata.json"]
    if thumb_key:
        keys.append(thumb_key)
    return list(dict.fromkeys(keys))


def _delete_one(cfg: S3Config, key: str) -> None:
    path = cfg.object_path(key)
    request = urllib.request.Request(  # noqa: S310 (внутренний адрес хранилища из настроек)
        cfg.url(path), method="DELETE", headers=sign_headers(cfg, "DELETE", path)
    )
    try:
        with _OPENER.open(request, timeout=TIMEOUT_S):
            return
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return  # уже нет
        raise StorageError(f"{key}: the storage answered {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise StorageError(f"{key}: the storage is unreachable ({type(exc).__name__})") from exc


async def delete_objects(cfg: S3Config, keys: Iterable[str]) -> None:
    """Удаляет объекты; если хоть один не удалился, StorageError (остальные удалены)."""
    gate = asyncio.Semaphore(CONCURRENCY)
    unique = list(dict.fromkeys(keys))

    async def one(key: str) -> str | None:
        async with gate:
            try:
                await asyncio.to_thread(_delete_one, cfg, key)
            except StorageError as exc:
                return str(exc)
            return None

    failures = [m for m in await asyncio.gather(*(one(k) for k in unique)) if m]
    if failures:
        logger.warning("storage delete failed for %d of %d object(s)", len(failures), len(unique))
        raise StorageError("; ".join(failures[:3]) + (" ..." if len(failures) > 3 else ""))
