"""Докачка после обрыва: Range от принятого, а на 200 вместо 206 кусок качается заново (5.20)."""

import hashlib
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from agent.downloader import DownloadOutcome

# real_hosts подключается из test_agent_downloader_real: список разрешённых хостов для CDN
from test_agent_downloader_real import (
    AUDIO_FILE,
    EXPECTED,
    VIDEO_FILE,
    Harness,
    real_hosts,  # noqa: F401
    site_handler,
)

VIDEO_URL = "v1080.mp4"


class CutStream(httpx.AsyncByteStream):
    """Тело, которое обрывается ошибкой связи после `keep` байт (как разрыв соединения)."""

    def __init__(self, body: bytes, keep: int) -> None:
        self._body, self._keep = body, keep

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._body[: self._keep]
        raise httpx.ReadError("connection reset")


def cut_first_video_block(keep: int, ranges: list[str]):  # type: ignore[no-untyped-def]
    """Первый запрос блока видео рвётся на `keep` байтах, остальное отдаёт «сайт»."""
    cut = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if VIDEO_URL in str(request.url):
            ranges.append(header)
            if not cut["done"] and header.startswith("bytes=0-"):
                cut["done"] = True
                start, end = (int(x) for x in header.removeprefix("bytes=").split("-"))
                return httpx.Response(
                    206,
                    stream=CutStream(VIDEO_FILE[start : end + 1], keep),
                    headers={"Content-Range": f"bytes {start}-{end}/{len(VIDEO_FILE)}"},
                )
        return site_handler(request)

    return handler


async def test_a_connection_cut_mid_block_is_resumed_from_the_received_byte(
    tmp_path: Path,
) -> None:
    ranges: list[str] = []
    h = Harness(tmp_path, cut_first_video_block(700, ranges), block_bytes=4000)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert ranges[:2] == ["bytes=0-3099", "bytes=700-3099"]
    assert h.paths.video.read_bytes() == EXPECTED
    # хеш посчитан по всему файлу, а не по куску «до обрыва» плюс повтор
    sha = hashlib.sha256(EXPECTED).hexdigest()
    assert h.coordinator.dones[0][3] == sha


async def test_several_cuts_in_a_row_keep_adding_to_the_same_block(tmp_path: Path) -> None:
    ranges: list[str] = []
    cuts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if VIDEO_URL in str(request.url) and header.startswith("bytes=") and cuts["n"] < 3:
            first_block = header.endswith("-3099")
            if first_block:
                ranges.append(header)
                cuts["n"] += 1
                start, end = (int(x) for x in header.removeprefix("bytes=").split("-"))
                return httpx.Response(
                    206,
                    stream=CutStream(VIDEO_FILE[start : end + 1], 400),
                    headers={"Content-Range": f"bytes {start}-{end}/{len(VIDEO_FILE)}"},
                )
        return site_handler(request)

    h = Harness(tmp_path, handler, block_bytes=4000)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert ranges == ["bytes=0-3099", "bytes=400-3099", "bytes=800-3099"]
    assert h.paths.video.read_bytes() == EXPECTED


async def test_the_resumed_part_may_come_without_a_content_range(tmp_path: Path) -> None:
    """Сайт может не прислать Content-Range: тогда верим запросу, а не заголовку."""
    ranges: list[str] = []
    cut = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if VIDEO_URL in str(request.url):
            ranges.append(header)
            if not cut["done"] and header.startswith("bytes=0-"):
                cut["done"] = True
                return httpx.Response(206, stream=CutStream(VIDEO_FILE[:900], 900))
        return site_handler(request)

    h = Harness(tmp_path, handler, block_bytes=4000)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == EXPECTED


async def test_a_resumed_range_answered_with_another_range_starts_the_block_over(
    tmp_path: Path,
) -> None:
    ranges: list[str] = []
    state = {"cut": False, "lied": False}

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if VIDEO_URL in str(request.url):
            ranges.append(header)
            if not state["cut"] and header.startswith("bytes=0-"):
                state["cut"] = True
                return httpx.Response(
                    206,
                    stream=CutStream(VIDEO_FILE[:500], 500),
                    headers={"Content-Range": f"bytes 0-3099/{len(VIDEO_FILE)}"},
                )
            if state["cut"] and not state["lied"] and header.startswith("bytes=500-"):
                state["lied"] = True  # просили с 500-го, а «сайт» отвечает с 0-го
                return httpx.Response(
                    206,
                    content=VIDEO_FILE[:3100],
                    headers={"Content-Range": f"bytes 0-3099/{len(VIDEO_FILE)}"},
                )
        return site_handler(request)

    h = Harness(tmp_path, handler, block_bytes=4000)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == EXPECTED  # ни дубля, ни дыры
    assert ranges[:3] == ["bytes=0-3099", "bytes=500-3099", "bytes=0-3099"]


async def test_a_416_on_the_resumed_range_starts_the_block_over(tmp_path: Path) -> None:
    state = {"cut": False, "refused": False}

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if VIDEO_URL in str(request.url):
            if not state["cut"] and header.startswith("bytes=0-"):
                state["cut"] = True
                return httpx.Response(206, stream=CutStream(VIDEO_FILE[:300], 300))
            if state["cut"] and not state["refused"] and header.startswith("bytes=300-"):
                state["refused"] = True
                return httpx.Response(416)
        return site_handler(request)

    h = Harness(tmp_path, handler, block_bytes=4000)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == EXPECTED


async def test_a_200_for_the_resumed_range_of_a_big_block_is_a_failure(tmp_path: Path) -> None:
    """Блок файла в гигабайт: 200 вместо 206 означает целый файл, его не качаем."""
    state = {"cut": False}

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if VIDEO_URL in str(request.url):
            if not state["cut"] and header.startswith("bytes=0-"):
                state["cut"] = True
                return httpx.Response(206, stream=CutStream(VIDEO_FILE[:300], 300))
            if state["cut"]:
                return httpx.Response(200, content=VIDEO_FILE)  # Range проигнорирован
        return site_handler(request)

    h = Harness(tmp_path, handler, block_bytes=4000)
    assert await h.run() is DownloadOutcome.FAILED
    assert list(h.paths.directory.iterdir()) == []
    assert h.coordinator.dones == []


async def test_endless_cuts_end_in_a_failure_and_leave_no_files(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if VIDEO_URL in str(request.url) and header.startswith("bytes="):
            start, end = (int(x) for x in header.removeprefix("bytes=").split("-"))
            return httpx.Response(
                206,
                stream=CutStream(VIDEO_FILE[start : end + 1], 10),
                headers={"Content-Range": f"bytes {start}-{end}/{len(VIDEO_FILE)}"},
            )
        return site_handler(request)

    h = Harness(tmp_path, handler, block_bytes=4000)
    assert await h.run() is DownloadOutcome.FAILED
    assert list(h.paths.directory.iterdir()) == []


async def test_a_cut_in_the_audio_track_is_resumed_too(tmp_path: Path) -> None:
    ranges: list[str] = []
    cut = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if "audio.mp4" in str(request.url):
            ranges.append(header)
            if not cut["done"] and header.startswith("bytes=0-"):
                cut["done"] = True
                start, end = (int(x) for x in header.removeprefix("bytes=").split("-"))
                return httpx.Response(
                    206,
                    stream=CutStream(AUDIO_FILE[start : end + 1], 120),
                    headers={"Content-Range": f"bytes {start}-{end}/{len(AUDIO_FILE)}"},
                )
        return site_handler(request)

    h = Harness(tmp_path, handler, block_bytes=4000)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert ranges[1].startswith("bytes=120-")
    assert h.paths.video.read_bytes() == EXPECTED


# --- сегменты целиком (форма мока): остаток просим через `bytes=N-` -------------------------

SEG = [bytes([i]) * 1000 for i in range(1, 4)]
WHOLE = b"".join(SEG)
SITE = "http://mock:8001"
MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=640x360\nmedia.m3u8\n"
MEDIA = "#EXTM3U\n" + "".join(f"#EXTINF:4,\nseg/{i}.ts\n" for i in range(len(SEG)))


def mock_shape(*, cut_segment: int | None, keep: int, ignore_range: bool, ranges: list[str]):  # type: ignore[no-untyped-def]
    state = {"cut": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        header = request.headers.get("range")
        if path == "/abc/master.m3u8":
            return httpx.Response(200, text=MASTER)
        if path == "/abc/media.m3u8":
            return httpx.Response(200, text=MEDIA)
        index = int(path.rsplit("/", 1)[1].removesuffix(".ts"))
        body = SEG[index]
        ranges.append(f"{index}:{header or '-'}")
        if index == cut_segment and not state["cut"]:
            state["cut"] = True
            return httpx.Response(200, stream=CutStream(body, keep))
        if header and not ignore_range:
            start = int(header.removeprefix("bytes=").rstrip("-"))
            return httpx.Response(
                206,
                content=body[start:],
                headers={"Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}"},
            )
        return httpx.Response(200, content=body)

    return handler


async def run_mock_shape(tmp_path: Path, handler) -> tuple[Harness, DownloadOutcome]:  # type: ignore[no-untyped-def]
    from agent.downloadq import DownloadJob

    h = Harness(tmp_path, handler, block_bytes=4000)
    job = DownloadJob(item_id=3, external_id=42, manifest_url=f"{SITE}/abc/master.m3u8", title="t")
    h.ctx.max_height = None
    outcome = await h.run_job(job)
    return h, outcome


@pytest.fixture
def mock_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_TARGET_HOSTS", "mock")


async def test_a_whole_segment_cut_mid_body_is_completed_with_an_open_range(
    tmp_path: Path, mock_hosts: None
) -> None:
    ranges: list[str] = []
    h, outcome = await run_mock_shape(
        tmp_path, mock_shape(cut_segment=1, keep=400, ignore_range=False, ranges=ranges)
    )
    assert outcome is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == WHOLE
    assert ranges == ["0:-", "1:-", "1:bytes=400-", "2:-"]
    assert h.coordinator.dones[0][3] == hashlib.sha256(WHOLE).hexdigest()


async def test_a_server_that_ignores_the_range_of_a_whole_segment_gets_it_again_from_scratch(
    tmp_path: Path, mock_hosts: None
) -> None:
    ranges: list[str] = []
    h, outcome = await run_mock_shape(
        tmp_path, mock_shape(cut_segment=1, keep=400, ignore_range=True, ranges=ranges)
    )
    assert outcome is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == WHOLE  # ни дубля первых 400 байт, ни дыры
    assert h.coordinator.dones[0][3] == hashlib.sha256(WHOLE).hexdigest()
    assert ranges == ["0:-", "1:-", "1:bytes=400-", "2:-"]
