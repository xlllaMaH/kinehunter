"""Заливка готового видео в S3-хранилище (11.04): `{id}/video.mp4` и `{id}/metadata.json`.

Объект строится из числового id (как путь на диске), никогда из названия. Заливка идемпотентна:
перед ней HEAD, и если объект уже лежит с тем же размером и sha256 в метаданных, видео не
отправляется второй раз. После заливки HEAD сверяет размер. Локальный файл перечитывается и
сверяется с metadata.json (`existing_file`): битый или подменённый файл в хранилище не уходит.
"""

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

import httpx
from shared.s3 import S3Config

from agent.config import AgentSettings
from agent.downloader import existing_file
from agent.s3 import S3Client, S3Error
from agent.storage import item_paths

logger = logging.getLogger("agent.upload")


class UploadError(Exception):
    """Видео не удалось залить: файла нет, он повреждён или хранилище отказало.

    `retryable=False`: повтор ничего не изменит (локального файла нет или он не совпал с
    metadata.json); хранилище, наоборот, может ответить при следующей попытке.
    """

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class UploadResult:
    key: str  # ключ видео в бакете
    size: int
    sha256: str
    skipped: bool  # объект уже лежал в хранилище, заливка не понадобилась


def video_key(external_id: int) -> str:
    return f"{external_id}/video.mp4"


def metadata_key(external_id: int) -> str:
    return f"{external_id}/metadata.json"


def build_s3_client(settings: AgentSettings, http: httpx.AsyncClient) -> S3Client | None:
    """Клиент хранилища или None, если оно не настроено (заливка выключена)."""
    if not settings.s3_enabled or settings.s3_secret is None:
        return None
    cfg = S3Config(
        endpoint=settings.s3_endpoint,
        bucket=settings.s3_bucket,
        access_key=settings.s3_access_key_id,
        secret_key=settings.s3_secret.get_secret_value(),
        region=settings.s3_region,
        sign_host=settings.s3_sign_host or None,
    )
    return S3Client(cfg, http)


async def upload_item(s3: S3Client, root: Path, external_id: int) -> UploadResult:
    paths = item_paths(root, external_id)
    local = await asyncio.to_thread(existing_file, paths)
    if local is None:
        raise UploadError(
            f"{external_id}: the local file is missing or does not match metadata", retryable=False
        )
    key = video_key(external_id)
    try:
        info = await s3.head(key)
        skipped = (
            info is not None
            and info.size == local.size
            and info.metadata.get("sha256") == local.sha256
        )
        if not skipped:
            await s3.put_file(key, paths.video, "video/mp4", {"sha256": local.sha256})
            stored = await s3.head(key)
            if stored is None or stored.size != local.size:
                raise UploadError(f"{external_id}: the stored object does not match the file")
        meta = await asyncio.to_thread(paths.metadata.read_bytes)
        await s3.put_bytes(metadata_key(external_id), meta, "application/json")
    except S3Error as exc:
        raise UploadError(f"{external_id}: {exc}") from exc
    return UploadResult(key=key, size=local.size, sha256=local.sha256, skipped=skipped)
