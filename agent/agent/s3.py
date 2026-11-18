"""Минимальный клиент S3 на httpx (11.04): HEAD, PUT, multipart, DELETE.

Только то, что нужно агенту для заливки видео в Garage. Подпись SigV4 в `shared.s3`. Файл читается
по частям (`part_size`), в памяти одновременно одна часть. Каждый запрос повторяется при сбое сети
и ответах 5xx: тело части лежит в памяти, поэтому повтор безопасен. Заливка идемпотентна: ключ
объекта строится из id видео, повторный PUT заменяет объект теми же байтами.
"""

import asyncio
import logging
import random
import re
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import httpx
from shared.s3 import UNSIGNED_PAYLOAD, S3Config, sign_headers

logger = logging.getLogger("agent.s3")

DEFAULT_PART_SIZE = 16 * 1024 * 1024  # минимум S3 для части 5 МиБ, последняя может быть меньше
MAX_PARTS = 10_000
RETRY_STATUSES = {500, 502, 503, 504}
META_PREFIX = "x-amz-meta-"


class S3Error(Exception):
    """Хранилище отказало или недоступно после повторов."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ObjectInfo:
    size: int
    metadata: dict[str, str]  # x-amz-meta-* без префикса, ключи в нижнем регистре


class S3Client:
    def __init__(
        self,
        cfg: S3Config,
        http: httpx.AsyncClient,
        *,
        part_size: int = DEFAULT_PART_SIZE,
        attempts: int = 4,
        backoff_s: float = 0.5,
    ) -> None:
        if part_size < 5 * 1024 * 1024 and part_size != 0:
            logger.warning("part size below the S3 minimum of 5 MiB: only for tests")
        self.cfg = cfg
        self._http = http
        self.part_size = part_size
        self._attempts = attempts
        self._backoff_s = backoff_s

    async def _request(
        self,
        method: str,
        key: str,
        *,
        query: Mapping[str, str] | None = None,
        body: bytes = b"",
        headers: Mapping[str, str] | None = None,
        ok: tuple[int, ...] = (200,),
    ) -> httpx.Response:
        path = self.cfg.object_path(key)
        last: Exception | None = None
        for attempt in range(self._attempts):
            # подпись зависит от времени: на каждую попытку новая
            signed = sign_headers(
                self.cfg,
                method,
                path,
                query=query,
                payload_hash=UNSIGNED_PAYLOAD,
                extra_headers=headers,
            )
            try:
                response = await self._http.request(
                    method,
                    self.cfg.url(path, query),
                    content=body or None,
                    headers=signed,
                    timeout=httpx.Timeout(60.0, connect=10.0),
                )
            except httpx.TransportError as exc:
                last = exc
            else:
                if response.status_code in ok:
                    return response
                if response.status_code not in RETRY_STATUSES:
                    raise S3Error(
                        f"{method} {key}: {response.status_code} {_error_code(response)}",
                        response.status_code,
                    )
                last = S3Error(f"{method} {key}: {response.status_code}", response.status_code)
            if attempt + 1 < self._attempts:
                pause = self._backoff_s * 2**attempt
                await asyncio.sleep(pause + random.uniform(0, pause / 4))
        status = last.status if isinstance(last, S3Error) else None
        raise S3Error(f"{method} {key} failed after {self._attempts} attempts: {last!r}", status)

    async def head(self, key: str) -> ObjectInfo | None:
        """Размер и пользовательские метаданные объекта или None, если его нет."""
        try:
            response = await self._request("HEAD", key, ok=(200,))
        except S3Error as exc:
            if exc.status == 404:
                return None
            raise
        meta = {
            name[len(META_PREFIX) :].lower(): value
            for name, value in response.headers.items()
            if name.lower().startswith(META_PREFIX)
        }
        return ObjectInfo(size=int(response.headers.get("content-length", "0")), metadata=meta)

    async def delete(self, key: str) -> None:
        await self._request("DELETE", key, ok=(200, 204))

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> None:
        await self._request(
            "PUT", key, body=data, headers=_put_headers(content_type, metadata), ok=(200,)
        )

    async def put_file(
        self,
        key: str,
        path: Path,
        content_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> int:
        """Заливает файл: малый одним PUT, большой через multipart. Возвращает число частей."""
        size = (await asyncio.to_thread(path.stat)).st_size
        if size <= self.part_size:
            data = await asyncio.to_thread(path.read_bytes)
            await self.put_bytes(key, data, content_type, metadata)
            return 1
        parts_needed = -(-size // self.part_size)
        if parts_needed > MAX_PARTS:
            raise S3Error(f"{key}: {parts_needed} parts exceed the limit of {MAX_PARTS}")
        upload_id = await self._create_multipart(key, content_type, metadata)
        try:
            etags = []
            with path.open("rb") as stream:
                for number in range(1, parts_needed + 1):
                    chunk = await asyncio.to_thread(stream.read, self.part_size)
                    etags.append(await self._upload_part(key, upload_id, number, chunk))
            await self._complete(key, upload_id, etags)
        except BaseException:
            # недозалитые части занимают место, пока их не отменишь
            try:
                await self._request("DELETE", key, query={"uploadId": upload_id}, ok=(200, 204))
            except Exception:  # noqa: BLE001 (отмена best effort, главная ошибка важнее)
                logger.warning("could not abort the multipart upload of %s", key)
            raise
        return parts_needed

    async def _create_multipart(
        self, key: str, content_type: str, metadata: Mapping[str, str] | None
    ) -> str:
        response = await self._request(
            "POST", key, query={"uploads": ""}, headers=_put_headers(content_type, metadata)
        )
        match = re.search(r"<UploadId>([^<]+)</UploadId>", response.text)
        if match is None:
            raise S3Error(f"{key}: no UploadId in the response")
        return match.group(1)

    async def _upload_part(self, key: str, upload_id: str, number: int, chunk: bytes) -> str:
        response = await self._request(
            "PUT",
            key,
            query={"partNumber": str(number), "uploadId": upload_id},
            body=chunk,
            ok=(200,),
        )
        etag = response.headers.get("etag")
        if not etag:
            raise S3Error(f"{key}: part {number} came back without an ETag")
        return etag

    async def _complete(self, key: str, upload_id: str, etags: list[str]) -> None:
        root = ET.Element("CompleteMultipartUpload")
        for number, etag in enumerate(etags, start=1):
            part = ET.SubElement(root, "Part")
            ET.SubElement(part, "PartNumber").text = str(number)
            ET.SubElement(part, "ETag").text = etag
        response = await self._request(
            "POST",
            key,
            query={"uploadId": upload_id},
            body=ET.tostring(root),
            headers={"content-type": "application/xml"},
        )
        # S3 может ответить 200 и всё равно сообщить об ошибке в теле
        if "<Error>" in response.text:
            raise S3Error(f"{key}: complete failed: {_error_code(response)}")


def _put_headers(content_type: str, metadata: Mapping[str, str] | None) -> dict[str, str]:
    headers = {"content-type": content_type}
    for name, value in (metadata or {}).items():
        headers[META_PREFIX + name.lower()] = value
    return headers


def _error_code(response: httpx.Response) -> str:
    match = re.search(r"<Code>([^<]+)</Code>", response.text)
    return match.group(1) if match else ""
