"""Скачивание в форме настоящего сайта: звук отдельно, fMP4 с диапазонами, склейка ffmpeg."""

import asyncio
import hashlib
import random
from pathlib import Path

import httpx
import pytest
from agent.downloader import (
    DownloadContext,
    DownloadFailedError,
    DownloadOutcome,
    ffmpeg_mux,
    process_download,
)
from agent.downloadq import DownloadJob
from agent.ratelimit import RateLimiter
from agent.storage import item_paths
from agent.target import TargetClient
from shared.protocol import DownloadClaimResponse, OkResponse

CDN = "https://edge-ams-1.kinescopecdn.net"
SITE = "https://kinescope.io"
MANIFEST = f"{SITE}/uuid/master.m3u8"

VIDEO_FILE = bytes(range(256)) * 40  # 10 240 байт: «fMP4» видео
AUDIO_FILE = bytes(reversed(range(256))) * 8  # 2 048 байт: «fMP4» звук


def piece_lines(file: bytes, url: str, size: int) -> str:
    lines, offset = "", 0
    # init-кусок 100 байт, дальше куски по `size` байт
    while offset < len(file):
        length = min(size, len(file) - offset) if offset else 100
        lines += f"#EXTINF:4,\n#EXT-X-BYTERANGE:{length}@{offset}\n{url}\n" if offset else ""
        offset += length
    return lines


def media(file: bytes, url: str) -> str:
    return (
        f'#EXTM3U\n#EXT-X-MAP:URI="{url}",BYTERANGE="100@0"\n'
        + piece_lines(file, url, 1000)
        + "#EXT-X-ENDLIST\n"
    )


MASTER = (
    '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="en",DEFAULT=YES,URI="audio.m3u8"\n'
    '#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=640x360,AUDIO="a"\nv360.m3u8\n'
    '#EXT-X-STREAM-INF:BANDWIDTH=2,RESOLUTION=1920x1080,AUDIO="a"\nv1080.m3u8\n'
)
FILES = {
    "/v1080.mp4": VIDEO_FILE,
    "/v360.mp4": b"low-quality" * 50,
    "/audio.mp4": AUDIO_FILE,
}


class Coordinator:
    def __init__(self) -> None:
        self.dones: list[tuple[int, str, int, str]] = []

    async def claim_download(self, item_id: int) -> DownloadClaimResponse:
        return DownloadClaimResponse(granted=True, download_id=9)

    async def download_done(
        self, download_id: int, path: str, size: int, sha256: str
    ) -> OkResponse:
        self.dones.append((download_id, path, size, sha256))
        return OkResponse()


def site_handler(request: httpx.Request, *, honour_range: bool = True) -> httpx.Response:
    url, path = str(request.url), request.url.path
    if url == MANIFEST:
        return httpx.Response(200, text=MASTER)
    playlists = {
        "/uuid/v1080.m3u8": media(VIDEO_FILE, f"{CDN}/v1080.mp4?kcd=A"),
        "/uuid/v360.m3u8": media(FILES["/v360.mp4"], f"{CDN}/v360.mp4?kcd=A"),
        "/uuid/audio.m3u8": media(AUDIO_FILE, f"{CDN}/audio.mp4?kcd=A"),
    }
    if request.url.host == "kinescope.io" and path in playlists:
        return httpx.Response(200, text=playlists[path])
    if request.url.host.endswith("kinescopecdn.net") and path in FILES:
        body = FILES[path]
        header = request.headers.get("range")
        if header and honour_range:
            start, end = (int(x) for x in header.removeprefix("bytes=").split("-"))
            return httpx.Response(206, content=body[start : end + 1])
        return httpx.Response(200, content=body)
    return httpx.Response(404)


def _join(video: Path, audio: Path, out: Path) -> None:
    out.write_bytes(video.read_bytes() + b"|" + audio.read_bytes())


async def fake_mux(video: Path, audio: Path, out: Path) -> None:
    """Вместо ffmpeg: склеивает байты так, чтобы тест видел, что склеили именно эти дорожки."""
    await asyncio.to_thread(_join, video, audio, out)


class Harness:
    def __init__(self, tmp_path: Path, handler=site_handler, **ctx_kwargs: object) -> None:  # type: ignore[no-untyped-def]
        self.requests: list[httpx.Request] = []
        self.coordinator = Coordinator()
        self.stop = asyncio.Event()
        self.storage = tmp_path / "storage"

        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        async def pause(stop: asyncio.Event, seconds: float) -> bool:
            return stop.is_set()

        limiter = RateLimiter(lambda: 1000.0, ceiling=50.0)
        http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.ctx = DownloadContext(
            client=self.coordinator,  # type: ignore[arg-type]
            target=TargetClient(http, limiter=limiter),
            limiter=limiter,
            storage=self.storage,
            stop=self.stop,
            pause=pause,
            rng=random.Random(1),
            mux=fake_mux,
            **ctx_kwargs,  # type: ignore[arg-type]
        )

    async def run(self) -> DownloadOutcome:
        job = DownloadJob(item_id=3, external_id=42, manifest_url=MANIFEST, title="t")
        return await self.run_job(job)

    async def run_job(self, job: DownloadJob) -> DownloadOutcome:
        return await asyncio.wait_for(process_download(self.ctx, job), timeout=10)

    @property
    def paths(self):  # type: ignore[no-untyped-def]
        return item_paths(self.storage, 42)


EXPECTED = VIDEO_FILE + b"|" + AUDIO_FILE


@pytest.fixture(autouse=True)
def real_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_TARGET_HOSTS", "kinescope.io,*.kinescopecdn.net")


async def test_video_and_audio_are_downloaded_separately_and_joined(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == EXPECTED
    # sha256 считается от готового файла после склейки, а не от дорожек
    sha = hashlib.sha256(EXPECTED).hexdigest()
    assert h.coordinator.dones == [(9, "0/42/video.mp4", len(EXPECTED), sha)]
    assert {p.name for p in h.paths.directory.iterdir()} == {"video.mp4", "metadata.json"}


async def test_the_best_quality_within_the_cap_is_chosen(tmp_path: Path) -> None:
    low = Harness(tmp_path / "low", max_height=360)
    assert await low.run() is DownloadOutcome.COMPLETED
    assert not any("v1080" in str(r.url) for r in low.requests)
    assert low.paths.video.read_bytes().startswith(FILES["/v360.mp4"][:100])

    best = Harness(tmp_path / "best")  # потолок по умолчанию 1080
    await best.run()
    assert any("v1080.mp4" in str(r.url) for r in best.requests)


async def test_ranges_are_merged_so_that_a_track_takes_few_requests(tmp_path: Path) -> None:
    h = Harness(tmp_path, block_bytes=4000)
    await h.run()
    video = [r for r in h.requests if "v1080.mp4" in str(r.url)]
    # начальный сегмент и куски по 1000 байт идут вплотную и сливаются в блоки не больше 4000 байт
    assert len(video) < 12
    assert video[0].headers["range"] == "bytes=0-3099"
    assert all(r.headers["range"].startswith("bytes=") for r in video)


async def test_a_server_that_ignores_the_range_fails_the_download_without_retries(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path, lambda r: site_handler(r, honour_range=False))
    assert await h.run() is DownloadOutcome.FAILED
    assert sum("v1080.mp4" in str(r.url) for r in h.requests) == 1
    assert list(h.paths.directory.iterdir()) == []
    assert h.coordinator.dones == []


async def test_a_short_range_answer_is_completed_with_a_range_for_the_rest(
    tmp_path: Path,
) -> None:
    ranges: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("range") or ""
        if "v1080.mp4" in str(request.url) and header.startswith("bytes=0-"):
            ranges.append(header)
            return httpx.Response(206, content=VIDEO_FILE[:500])  # обрезано на 500 байтах
        if "v1080.mp4" in str(request.url):
            ranges.append(header)
        return site_handler(request)

    h = Harness(tmp_path, handler, block_bytes=4000)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == EXPECTED
    # первый запрос обрезан, второй просит только недостающее: с 500-го байта, а не с нуля
    assert ranges[0] == "bytes=0-3099"
    assert ranges[1] == "bytes=500-3099"


async def test_a_failed_join_leaves_no_files_and_reports_nothing(tmp_path: Path) -> None:
    async def broken(video: Path, audio: Path, out: Path) -> None:
        await asyncio.to_thread(out.write_bytes, b"half")
        raise DownloadFailedError("ffmpeg failed (exit 1): boom")

    h = Harness(tmp_path)
    h.ctx.mux = broken
    assert await h.run() is DownloadOutcome.FAILED
    assert list(h.paths.directory.iterdir()) == []
    assert h.coordinator.dones == []


async def test_a_cdn_host_outside_the_allowed_masks_is_never_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOWED_TARGET_HOSTS", "kinescope.io,*.kinescopecdn.net")
    evil = "https://edge.evil.example/v1080.mp4?kcd=A"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/uuid/v1080.m3u8":
            return httpx.Response(200, text=media(VIDEO_FILE, evil))
        return site_handler(request)

    h = Harness(tmp_path, handler)
    assert await h.run() is DownloadOutcome.FAILED
    assert not any("evil" in str(r.url) for r in h.requests)


async def test_the_real_hosts_pass_the_allowlist_when_it_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ALLOWED_TARGET_HOSTS", "kinescope.io,*.kinescopecdn.net")
    h = Harness(tmp_path)
    assert await h.run() is DownloadOutcome.COMPLETED


async def test_without_the_real_hosts_in_the_allowlist_nothing_is_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALLOWED_TARGET_HOSTS", raising=False)  # по умолчанию только мок
    h = Harness(tmp_path)
    assert await h.run() is DownloadOutcome.FAILED
    assert h.requests == []


async def test_a_missing_ffmpeg_is_a_clear_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))  # в каталоге нет ffmpeg
    with pytest.raises(DownloadFailedError, match="not installed"):
        await ffmpeg_mux(tmp_path / "v", tmp_path / "a", tmp_path / "o")
