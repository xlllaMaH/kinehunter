"""Настоящий Garage в Docker (11.11): заливка, Range по presigned URL и отсутствие дублей.

Образ тот же, что в docker-compose (v2.5.0): тест проверяет то, чего не покажет фейковое
хранилище, а именно что наша подпись SigV4 принимается настоящим сервером для PUT, multipart,
HEAD и ссылки, и что Garage отвечает 206 на Range.
"""

import importlib.util
import json
import os
import re
import secrets
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from agent.downloader import hash_file
from agent.s3 import S3Client
from agent.storage import item_paths
from agent.uploader import metadata_key, upload_item, video_key
from shared.s3 import S3Config, presign_get, sign_headers
from testcontainers.core.container import DockerContainer

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
IMAGE = (
    "dxflrs/garage:v2.5.0@sha256:677e5b758e4425a325b811c425c026bf35a4bf42f7ddbaa773de3f4fd779a5a5"
)
ADMIN_TOKEN = secrets.token_urlsafe(24)
AGENT = ("GK" + secrets.token_hex(12), secrets.token_hex(32))
READ = ("GK" + secrets.token_hex(12), secrets.token_hex(32))


class Garage:
    def __init__(self, host: str, s3_port: int) -> None:
        self.endpoint = f"http://{host}:{s3_port}"


@pytest.fixture(scope="module")
def garage() -> Iterator[Garage]:
    try:
        import docker

        docker.from_env().ping()
    except Exception:
        pytest.skip("Docker is not available")
    container = (
        DockerContainer(IMAGE)
        .with_exposed_ports(3900, 3903)
        .with_env("GARAGE_RPC_SECRET", secrets.token_hex(32))
        .with_env("GARAGE_ADMIN_TOKEN", ADMIN_TOKEN)
        .with_volume_mapping(str(ROOT / "deploy/garage/garage.toml"), "/etc/garage.toml", "ro")
    )
    with container:
        host = container.get_container_host_ip()
        admin = f"http://{host}:{container.get_exposed_port(3903)}"
        # тот же скрипт настройки, что и в compose (раскладка, ключи, бакет)
        os.environ.update(
            GARAGE_ADMIN_URL=admin,
            GARAGE_ADMIN_TOKEN=ADMIN_TOKEN,
            S3_AGENT_KEY_ID=AGENT[0],
            S3_AGENT_SECRET=AGENT[1],
            S3_READ_KEY_ID=READ[0],
            S3_READ_SECRET=READ[1],
            S3_BUCKET="videos",
            S3_BUCKET_MAX_GB="1",
        )
        spec = importlib.util.spec_from_file_location("garage_init", ROOT / "deploy/garage/init.py")
        assert spec and spec.loader
        init = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(init)
        deadline = time.monotonic() + 60
        while True:
            try:
                init.main()
                break
            except SystemExit:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)
        yield Garage(host, int(container.get_exposed_port(3900)))


def agent_cfg(garage: Garage) -> S3Config:
    return S3Config(garage.endpoint, "videos", AGENT[0], AGENT[1])


def read_cfg(garage: Garage) -> S3Config:
    return S3Config(garage.endpoint, "videos", READ[0], READ[1])


def list_keys(cfg: S3Config, prefix: str) -> list[str]:
    query = {"list-type": "2", "prefix": prefix}
    headers = sign_headers(cfg, "GET", f"/{cfg.bucket}", query=query)
    request = urllib.request.Request(  # noqa: S310 (адрес поднятого нами контейнера)
        cfg.url(f"/{cfg.bucket}", query), headers=headers
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request) as response:
        return re.findall(r"<Key>([^<]+)</Key>", response.read().decode())


def make_video(root: Path, external_id: int, size: int) -> bytes:
    data = os.urandom(size)
    paths = item_paths(root, external_id)
    paths.directory.mkdir(parents=True)
    paths.video.write_bytes(data)
    file_size, sha = hash_file(paths.video)
    paths.metadata.write_text(
        json.dumps({"size": file_size, "sha256": sha, "title": "Тест"}), encoding="utf-8"
    )
    return data


async def test_upload_range_and_no_duplicates_on_a_real_garage(
    garage: Garage, tmp_path: Path
) -> None:
    data = make_video(tmp_path, 4_242, 12 * 1024 * 1024)  # 12 МБ: несколько частей по 5 МиБ
    async with httpx.AsyncClient(trust_env=False) as http:
        s3 = S3Client(agent_cfg(garage), http, part_size=5 * 1024 * 1024, backoff_s=0.1)
        first = await upload_item(s3, tmp_path, 4_242)
        assert first.skipped is False
        assert sorted(list_keys(agent_cfg(garage), "4242/")) == [
            metadata_key(4_242),
            video_key(4_242),
        ]
        second = await upload_item(s3, tmp_path, 4_242)  # повторная заливка
        assert second.skipped is True
        assert sorted(list_keys(agent_cfg(garage), "4242/")) == [
            metadata_key(4_242),
            video_key(4_242),
        ]  # второго объекта нет

        info = await s3.head(video_key(4_242))
        assert info is not None and info.size == len(data)

        # координатор выдаёт ссылку читающим ключом, браузер просит кусок с Range
        url = garage.endpoint + presign_get(read_cfg(garage), video_key(4_242), expires=600)
        ranged = await http.get(url, headers={"Range": "bytes=1000000-1000999"})
        assert ranged.status_code == 206
        assert ranged.headers["content-range"] == f"bytes 1000000-1000999/{len(data)}"
        assert ranged.content == data[1_000_000:1_001_000]
        whole = await http.get(url, headers={"Range": f"bytes={len(data) - 10}-"})
        assert whole.status_code == 206 and whole.content == data[-10:]

        # чужие запросы отвергаются: подмена пути в ссылке и запись читающим ключом
        assert (await http.get(url.replace("4242", "4243", 1))).status_code == 403
        reader = S3Client(read_cfg(garage), http)
        with pytest.raises(Exception, match="403"):
            await reader.put_bytes("9/video.mp4", b"x", "video/mp4")
