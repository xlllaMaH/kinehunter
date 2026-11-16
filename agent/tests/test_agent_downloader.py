import asyncio
import hashlib
import json
import random
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from agent.client import ConflictError, TransientError, UnauthorizedError
from agent.downloader import (
    DownloadContext,
    DownloadFailedError,
    DownloadOutcome,
    FetchedFile,
    existing_file,
    finalize,
    hash_file,
    process_download,
)
from agent.downloadq import DownloadJob
from agent.ratelimit import RateLimiter
from agent.storage import item_paths
from agent.target import TargetClient
from shared.protocol import DownloadClaimResponse, OkResponse

BASE = "http://mock:8001"
MANIFEST = f"{BASE}/abc/master.m3u8"
SEGMENTS = [b"first-", b"second-", b"third"]
BODY = b"".join(SEGMENTS)
SHA = hashlib.sha256(BODY).hexdigest()

MASTER = (
    "#EXTM3U\n"
    "#EXT-X-STREAM-INF:BANDWIDTH=360000,RESOLUTION=640x360\nmedia.m3u8?quality=360\n"
    "#EXT-X-STREAM-INF:BANDWIDTH=720000,RESOLUTION=1280x720\nmedia.m3u8?quality=720\n"
)
MEDIA = "#EXTM3U\n" + "".join(f"#EXTINF:4.0,\nseg/720/{i}.ts\n" for i in range(len(SEGMENTS)))

Script = Callable[[str, int], httpx.Response]  # (путь с запросом, номер обращения к нему)


class Coordinator:
    def __init__(self) -> None:
        self.claims: list[int] = []
        self.dones: list[tuple[int, str, int, str]] = []
        self.claim_reply: DownloadClaimResponse | Exception = DownloadClaimResponse(
            granted=True, download_id=77
        )
        self.done_error: Exception | None = None

    async def claim_download(self, item_id: int) -> DownloadClaimResponse:
        self.claims.append(item_id)
        if isinstance(self.claim_reply, Exception):
            raise self.claim_reply
        return self.claim_reply

    async def download_done(
        self, download_id: int, path: str, size: int, sha256: str
    ) -> OkResponse:
        if self.done_error is not None:
            raise self.done_error
        self.dones.append((download_id, path, size, sha256))
        return OkResponse()


def happy(path: str, attempt: int) -> httpx.Response:
    if path == "/abc/master.m3u8":
        return httpx.Response(200, text=MASTER)
    if path == "/abc/media.m3u8?quality=720":
        return httpx.Response(200, text=MEDIA)
    if path.startswith("/abc/seg/720/"):
        return httpx.Response(200, content=SEGMENTS[int(path.rsplit("/", 1)[1][:-3])])
    return httpx.Response(404)


class Harness:
    def __init__(self, tmp_path: Path, script: Script = happy, **ctx_kwargs: object) -> None:
        self.requests: list[str] = []
        self.coordinator = Coordinator()
        self.stop = asyncio.Event()
        self.pauses: list[float] = []
        self.storage = tmp_path / "storage"
        counts: dict[str, int] = {}

        async def pause(stop: asyncio.Event, seconds: float) -> bool:
            self.pauses.append(seconds)
            return stop.is_set()

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.raw_path.decode()
            self.requests.append(path)
            counts[path] = counts.get(path, 0) + 1
            return script(path, counts[path])

        limiter = RateLimiter(lambda: 1000.0)
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.ctx = DownloadContext(
            client=self.coordinator,  # type: ignore[arg-type]
            target=TargetClient(self.http, limiter=limiter),
            limiter=limiter,
            storage=self.storage,
            stop=self.stop,
            pause=pause,
            rng=random.Random(1),
            **ctx_kwargs,  # type: ignore[arg-type]
        )

    async def run(self, job: DownloadJob | None = None) -> DownloadOutcome:
        return await asyncio.wait_for(process_download(self.ctx, job or JOB), timeout=10)

    @property
    def paths(self):  # type: ignore[no-untyped-def]
        return item_paths(self.storage, JOB.external_id)


JOB = DownloadJob(item_id=5, external_id=1_000_042, manifest_url=MANIFEST, title="../../evil")


# --- обычный ход ----------------------------------------------------------------------------


async def test_the_best_variant_is_downloaded_checked_stored_and_reported(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert h.coordinator.claims == [5]
    assert h.paths.video.read_bytes() == BODY
    assert not h.paths.part.exists()
    assert h.coordinator.dones == [(77, "1/1000042/video.mp4", len(BODY), SHA)]
    assert not any("quality=360" in r for r in h.requests)  # худший вариант не трогали


async def test_the_metadata_is_written_next_to_the_file(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    await h.run()
    meta = json.loads(h.paths.metadata.read_text(encoding="utf-8"))
    assert meta["sha256"] == SHA
    assert meta["size"] == len(BODY)
    assert meta["title"] == "../../evil"  # название только данные, в путь не попадает
    assert {p.name for p in h.paths.directory.iterdir()} == {"video.mp4", "metadata.json"}


async def test_the_progress_is_visible_while_downloading_and_gone_afterwards(
    tmp_path: Path,
) -> None:
    h = Harness(tmp_path)
    seen: list[int] = []
    original = h.ctx.progress.__setitem__

    def spy(key: int, value: int) -> None:
        seen.append(value)
        original(key, value)

    h.ctx.progress = type("P", (dict,), {"__setitem__": lambda s, k, v: spy(k, v)})()
    await h.run()
    assert seen == [6, 13, 18]
    assert h.ctx.progress == {}


# --- claim ----------------------------------------------------------------------------------


async def test_without_a_granted_claim_nothing_is_downloaded(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.coordinator.claim_reply = DownloadClaimResponse(granted=False)
    assert await h.run() is DownloadOutcome.SKIPPED
    assert h.requests == []
    assert not h.storage.exists()


@pytest.mark.parametrize("error", [TransientError("x"), UnauthorizedError(401, "bad", "no")])
async def test_a_claim_that_cannot_be_asked_aborts_without_downloading(
    tmp_path: Path, error: Exception
) -> None:
    h = Harness(tmp_path)
    h.coordinator.claim_reply = error
    assert await h.run() is DownloadOutcome.ABORTED
    assert h.requests == []


async def test_a_refused_claim_fails_the_download(tmp_path: Path) -> None:
    from agent.client import CoordinatorError

    h = Harness(tmp_path)
    h.coordinator.claim_reply = CoordinatorError(409, "not_downloadable", "no file")
    assert await h.run() is DownloadOutcome.FAILED
    assert h.requests == []


# --- повторы и ошибки сегментов -------------------------------------------------------------


async def test_a_segment_that_fails_once_is_retried_without_a_trace_in_the_file(
    tmp_path: Path,
) -> None:
    def script(path: str, attempt: int) -> httpx.Response:
        if path.endswith("/1.ts") and attempt == 1:
            return httpx.Response(503)
        return happy(path, attempt)

    h = Harness(tmp_path, script)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == BODY
    assert h.coordinator.dones[0][3] == SHA
    assert len(h.pauses) == 1


async def test_a_segment_cut_in_the_middle_is_fetched_again_in_full(tmp_path: Path) -> None:
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield b"sec"
            raise httpx.ReadError("cut")

    def script(path: str, attempt: int) -> httpx.Response:
        if path.endswith("/1.ts") and attempt == 1:
            return httpx.Response(200, stream=Broken())
        return happy(path, attempt)

    h = Harness(tmp_path, script)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert h.paths.video.read_bytes() == BODY
    assert h.coordinator.dones[0][3] == SHA


async def test_a_429_with_retry_after_pauses_the_whole_agent_instead_of_sleeping(
    tmp_path: Path,
) -> None:
    def script(path: str, attempt: int) -> httpx.Response:
        if path.endswith("/0.ts") and attempt == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return happy(path, attempt)

    h = Harness(tmp_path, script)
    paused: list[float] = []
    h.ctx.limiter.pause_for = paused.append  # type: ignore[method-assign]
    assert await h.run() is DownloadOutcome.COMPLETED
    assert paused == [2.0]


async def test_forbidden_is_not_retried_and_leaves_no_files(tmp_path: Path) -> None:
    def script(path: str, attempt: int) -> httpx.Response:
        return httpx.Response(403) if path.endswith("/1.ts") else happy(path, attempt)

    h = Harness(tmp_path, script)
    assert await h.run() is DownloadOutcome.FAILED
    assert sum(r.endswith("/1.ts") for r in h.requests) == 1
    assert h.coordinator.dones == []
    assert list(h.paths.directory.iterdir()) == []


async def test_a_segment_that_keeps_failing_gives_up_after_the_attempts(tmp_path: Path) -> None:
    def script(path: str, attempt: int) -> httpx.Response:
        return httpx.Response(500) if path.endswith("/2.ts") else happy(path, attempt)

    h = Harness(tmp_path, script, max_attempts=3)
    assert await h.run() is DownloadOutcome.FAILED
    assert sum(r.endswith("/2.ts") for r in h.requests) == 3
    assert list(h.paths.directory.iterdir()) == []


async def test_a_master_that_is_not_a_playlist_fails(tmp_path: Path) -> None:
    def script(path: str, attempt: int) -> httpx.Response:
        return (
            httpx.Response(200, text="<html></html>")
            if path.endswith("master.m3u8")
            else happy(path, attempt)
        )

    h = Harness(tmp_path, script)
    assert await h.run() is DownloadOutcome.FAILED


async def test_a_host_outside_the_allowed_list_is_never_requested(tmp_path: Path) -> None:
    evil = DownloadJob(5, 9, "http://evil.example/abc/master.m3u8")
    h = Harness(tmp_path)
    assert await h.run(evil) is DownloadOutcome.FAILED
    assert h.requests == []


async def test_a_segment_on_a_foreign_host_is_refused_even_if_the_playlist_names_it(
    tmp_path: Path,
) -> None:
    def script(path: str, attempt: int) -> httpx.Response:
        if path == "/abc/media.m3u8?quality=720":
            return httpx.Response(200, text="#EXTM3U\nhttp://evil.example/x.ts\n")
        return happy(path, attempt)

    h = Harness(tmp_path, script)
    assert await h.run() is DownloadOutcome.FAILED
    assert not any("evil" in r for r in h.requests)


# --- остановка и отчёт ----------------------------------------------------------------------


async def test_a_stop_in_the_middle_removes_the_part_and_reports_nothing(tmp_path: Path) -> None:
    h = Harness(tmp_path)

    def script(path: str, attempt: int) -> httpx.Response:
        if path.endswith("/0.ts"):
            h.stop.set()
        return happy(path, attempt)

    h.http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: script(r.url.raw_path.decode(), 1))
    )
    h.ctx.target = TargetClient(h.http)
    assert await h.run() is DownloadOutcome.STOPPED
    assert h.coordinator.dones == []
    assert list(h.paths.directory.iterdir()) == []


@pytest.mark.parametrize("error", [TransientError("x"), UnauthorizedError(401, "bad", "no")])
async def test_when_done_cannot_be_reported_the_file_stays_for_the_next_try(
    tmp_path: Path, error: Exception
) -> None:
    h = Harness(tmp_path)
    h.coordinator.done_error = error
    assert await h.run() is DownloadOutcome.ABORTED
    assert h.paths.video.read_bytes() == BODY

    # повтор: файл цел, второй раз ничего не качаем, а done уходит
    h.coordinator.done_error = None
    before = len(h.requests)
    assert await h.run() is DownloadOutcome.COMPLETED
    assert len(h.requests) == before
    assert h.coordinator.dones == [(77, "1/1000042/video.mp4", len(BODY), SHA)]


async def test_a_refused_done_fails_the_download(tmp_path: Path) -> None:
    h = Harness(tmp_path)
    h.coordinator.done_error = ConflictError(409, "download_conflict", "other file")
    assert await h.run() is DownloadOutcome.FAILED


# --- проверка файла -------------------------------------------------------------------------


def test_finalize_refuses_a_part_that_differs_from_what_was_streamed(tmp_path: Path) -> None:
    paths = item_paths(tmp_path, 3)
    paths.directory.mkdir(parents=True)
    paths.part.write_bytes(BODY)
    with pytest.raises(DownloadFailedError, match="size"):
        finalize(paths, FetchedFile(len(BODY) + 1, SHA), JOB)
    with pytest.raises(DownloadFailedError, match="sha256"):
        finalize(paths, FetchedFile(len(BODY), "0" * 64), JOB)
    assert not paths.video.exists()


def test_finalize_refuses_an_empty_file(tmp_path: Path) -> None:
    paths = item_paths(tmp_path, 3)
    paths.directory.mkdir(parents=True)
    paths.part.write_bytes(b"")
    with pytest.raises(DownloadFailedError, match="empty"):
        finalize(paths, FetchedFile(0, hashlib.sha256(b"").hexdigest()), JOB)


def test_an_old_file_with_a_changed_content_is_not_trusted(tmp_path: Path) -> None:
    paths = item_paths(tmp_path, 3)
    paths.directory.mkdir(parents=True)
    paths.part.write_bytes(BODY)
    finalize(paths, FetchedFile(len(BODY), SHA), JOB)
    assert existing_file(paths) == FetchedFile(len(BODY), SHA)
    paths.video.write_bytes(BODY + b"x")
    assert existing_file(paths) is None
    assert hash_file(paths.video)[0] == len(BODY) + 1


# --- формула паузы повторов (5.19) ----------------------------------------------------------


@pytest.mark.parametrize(
    ("attempt", "low", "high"),
    [(0, 0.5, 0.625), (1, 1.0, 1.25), (3, 4.0, 5.0), (6, 30.0, 37.5), (30, 30.0, 37.5)],
)
def test_the_download_backoff_doubles_with_jitter_and_stops_at_the_cap(
    tmp_path: Path, attempt: int, low: float, high: float
) -> None:
    h = Harness(tmp_path)
    delays = {h.ctx.backoff(attempt) for _ in range(40)}
    assert all(low <= d <= high for d in delays)
    assert len(delays) > 1
