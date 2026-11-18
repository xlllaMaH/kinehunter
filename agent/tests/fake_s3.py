"""Общее для тестов заливки: фейковое S3-хранилище и готовое видео на диске."""

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote

import httpx
from agent.downloader import hash_file
from agent.storage import item_paths
from shared.s3 import S3Config

CFG = S3Config(
    endpoint="http://garage:3900", bucket="videos", access_key="GKtest", secret_key="s3cret"
)


class FakeS3:
    """Достаточно S3 для клиента: PUT, HEAD, DELETE и multipart; помнит все запросы."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.uploads: dict[str, dict[int, bytes]] = {}
        self.upload_meta: dict[str, tuple[str, dict[str, str]]] = {}
        self.requests: list[tuple[str, str, str]] = []  # (метод, ключ, строка запроса)
        self.fail_next: list[int] = []  # статусы, которыми ответить на ближайшие запросы

    def handle(self, request: httpx.Request) -> httpx.Response:
        key = unquote(request.url.path.removeprefix("/videos/"))
        query = parse_qs(request.url.query.decode(), keep_blank_values=True)
        self.requests.append((request.method, key, request.url.query.decode()))
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=GKtest/")
        assert "s3cret" not in str(request.headers)
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0))
        meta = {
            k.removeprefix("x-amz-meta-"): v
            for k, v in request.headers.items()
            if k.startswith("x-amz-meta-")
        }
        method = request.method
        if method == "HEAD":
            if key not in self.objects:
                return httpx.Response(404)
            data, stored = self.objects[key]
            return httpx.Response(
                200,
                headers={
                    "content-length": str(len(data)),
                    **{f"x-amz-meta-{k}": v for k, v in stored.items()},
                },
            )
        if method == "PUT" and "partNumber" in query:
            upload = self.uploads[query["uploadId"][0]]
            upload[int(query["partNumber"][0])] = request.content
            return httpx.Response(200, headers={"etag": f'"part{query["partNumber"][0]}"'})
        if method == "PUT":
            self.objects[key] = (request.content, meta)
            return httpx.Response(200)
        if method == "POST" and "uploads" in query:
            upload_id = f"u{len(self.uploads) + 1}"
            self.uploads[upload_id] = {}
            self.upload_meta[upload_id] = (key, meta)
            return httpx.Response(200, text=f"<R><UploadId>{upload_id}</UploadId></R>")
        if method == "POST":
            upload_id = query["uploadId"][0]
            parts = self.uploads.pop(upload_id)
            numbers = [
                int(n)
                for n in re.findall(r"<PartNumber>(\d+)</PartNumber>", request.content.decode())
            ]
            assert numbers == sorted(parts)  # части перечислены по порядку и все
            name, stored = self.upload_meta.pop(upload_id)
            self.objects[name] = (b"".join(parts[n] for n in numbers), stored)
            return httpx.Response(200, text="<CompleteMultipartUploadResult/>")
        if method == "DELETE" and "uploadId" in query:
            self.uploads.pop(query["uploadId"][0], None)
            return httpx.Response(204)
        if method == "DELETE":
            self.objects.pop(key, None)
            return httpx.Response(204)
        return httpx.Response(405)


def make_video(root: Path, external_id: int, data: bytes) -> str:
    """Готовое видео на диске, как после скачивания: video.mp4 и metadata.json."""
    paths = item_paths(root, external_id)
    paths.directory.mkdir(parents=True)
    paths.video.write_bytes(data)
    size, sha = hash_file(paths.video)
    paths.metadata.write_text(
        json.dumps({"external_id": external_id, "title": "Урок", "size": size, "sha256": sha}),
        encoding="utf-8",
    )
    return sha
