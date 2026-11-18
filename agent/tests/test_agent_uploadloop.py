"""Очередь и цикл заливки (11.05): повторы, метка, удаление локальной копии, сканер тома."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from agent.client import CoordinatorError, TransientError
from agent.downloadloop import download_loop
from agent.s3 import S3Client
from agent.storage import item_paths
from agent.uploadloop import (
    UPLOADED_NAME,
    UploadContext,
    UploadOutcome,
    UploadQueue,
    process_upload,
    rescan_loop,
    scan_unuploaded,
    upload_loop,
)
from fake_s3 import CFG, FakeS3, make_video


class FakeCoordinator:
    """Только upload_done: помнит вызовы и может отвечать ошибками по очереди."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, str, int, str]] = []
        self.thumb_keys: list[str | None] = []
        self.errors: list[Exception] = []

    async def upload_done(
        self, external_id: int, key: str, size: int, sha256: str, *, thumb_key: str | None = None
    ) -> object:
        self.calls.append((external_id, key, size, sha256))
        self.thumb_keys.append(thumb_key)
        if self.errors:
            raise self.errors.pop(0)
        return object()


async def no_pause(stop: asyncio.Event, seconds: float) -> bool:
    return not stop.is_set()


def make_ctx(
    fake: FakeS3, tmp_path: Path, coordinator: FakeCoordinator, **over: object
) -> UploadContext:
    s3 = S3Client(
        CFG,
        httpx.AsyncClient(transport=httpx.MockTransport(fake.handle)),
        part_size=1000,
        backoff_s=0,
    )
    return UploadContext(
        client=coordinator,  # type: ignore[arg-type]
        s3=s3,
        storage=tmp_path,
        stop=asyncio.Event(),
        pause=no_pause,
        **over,  # type: ignore[arg-type]
    )


@pytest.fixture
def fake() -> FakeS3:
    return FakeS3()


async def test_upload_reports_to_the_coordinator_and_writes_the_marker(
    fake: FakeS3, tmp_path: Path
) -> None:
    sha = make_video(tmp_path, 42, b"v" * 2500)
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator)
    assert await process_upload(ctx, 42) is UploadOutcome.UPLOADED
    assert coordinator.calls == [(42, "42/video.mp4", 2500, sha)]
    marker = json.loads((item_paths(tmp_path, 42).directory / UPLOADED_NAME).read_text("utf-8"))
    assert marker["sha256"] == sha and marker["recorded"] is True
    # локальная копия остаётся: удаление выключено по умолчанию
    assert item_paths(tmp_path, 42).video.exists()


async def test_second_pass_finds_the_video_in_s3_and_does_not_resend(
    fake: FakeS3, tmp_path: Path
) -> None:
    make_video(tmp_path, 1, b"a" * 3000)
    ctx = make_ctx(fake, tmp_path, FakeCoordinator())
    await process_upload(ctx, 1)
    fake.requests.clear()
    assert await process_upload(ctx, 1) is UploadOutcome.ALREADY
    assert not [r for r in fake.requests if r[1] == "1/video.mp4" and r[0] != "HEAD"]


async def test_local_copy_is_deleted_only_when_asked(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 2, b"b" * 1200)
    ctx = make_ctx(fake, tmp_path, FakeCoordinator(), delete_local=True)
    assert await process_upload(ctx, 2) is UploadOutcome.UPLOADED
    assert not item_paths(tmp_path, 2).directory.exists()  # файлы и пустой каталог убраны
    assert fake.objects["2/video.mp4"][0] == b"b" * 1200  # в хранилище остался


async def test_nothing_is_deleted_if_the_coordinator_did_not_confirm(
    fake: FakeS3, tmp_path: Path
) -> None:
    make_video(tmp_path, 3, b"c" * 1200)
    coordinator = FakeCoordinator()
    coordinator.errors = [TransientError("down")] * 10
    ctx = make_ctx(fake, tmp_path, coordinator, delete_local=True, max_attempts=3)
    assert await process_upload(ctx, 3) is UploadOutcome.FAILED
    assert item_paths(tmp_path, 3).video.exists()
    assert not (item_paths(tmp_path, 3).directory / UPLOADED_NAME).exists()  # метки нет
    assert len(coordinator.calls) == 3  # три попытки, потом ждёт сканер


async def test_a_transient_failure_is_retried_until_it_works(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 4, b"d" * 1500)
    fake.fail_next = [503] * 9  # три попытки клиента S3 на каждый из двух запросов: сначала сбой
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator, max_attempts=5)
    assert await process_upload(ctx, 4) is UploadOutcome.UPLOADED
    assert len(coordinator.calls) == 1


async def test_a_coordinator_that_does_not_know_the_file_keeps_the_local_copy(
    fake: FakeS3, tmp_path: Path
) -> None:
    make_video(tmp_path, 5, b"e" * 1200)
    coordinator = FakeCoordinator()
    coordinator.errors = [CoordinatorError(404, "unknown_file", "no such file")] * 10
    ctx = make_ctx(fake, tmp_path, coordinator, delete_local=True)
    assert await process_upload(ctx, 5) is UploadOutcome.UNRECORDED
    assert len(coordinator.calls) == ctx.max_attempts  # сперва повторы: это могла быть гонка
    assert item_paths(tmp_path, 5).video.exists()  # не удаляем: координатор о файле не знает
    marker = json.loads((item_paths(tmp_path, 5).directory / UPLOADED_NAME).read_text("utf-8"))
    assert marker["recorded"] is False


async def test_a_refusal_is_not_retried(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 6, b"f" * 1200)
    coordinator = FakeCoordinator()
    coordinator.errors = [CoordinatorError(409, "other", "no")] * 5
    ctx = make_ctx(fake, tmp_path, coordinator)
    assert await process_upload(ctx, 6) is UploadOutcome.FAILED
    assert len(coordinator.calls) == 1


async def test_a_missing_local_file_is_not_retried(fake: FakeS3, tmp_path: Path) -> None:
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator)
    assert await process_upload(ctx, 99) is UploadOutcome.FAILED
    assert not coordinator.calls and not fake.requests


async def test_stop_interrupts_the_retries(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 7, b"g" * 1200)
    coordinator = FakeCoordinator()
    coordinator.errors = [TransientError("down")] * 10
    ctx = make_ctx(fake, tmp_path, coordinator, max_attempts=5)

    async def stopping_pause(stop: asyncio.Event, seconds: float) -> bool:
        stop.set()
        return False

    ctx.pause = stopping_pause
    assert await process_upload(ctx, 7) is UploadOutcome.STOPPED


# --- очередь, цикл и сканер -----------------------------------------------------------------


async def test_queue_does_not_hold_a_video_twice() -> None:
    queue = UploadQueue()
    assert queue.add(1) is True and queue.add(1) is False
    assert len(queue) == 1
    assert await queue.get() == 1
    queue.done(1)
    assert queue.add(1) is True  # после обработки можно поставить снова


async def test_loop_uploads_queued_videos_and_stops(fake: FakeS3, tmp_path: Path) -> None:
    for external_id in (10, 11, 12):
        make_video(tmp_path, external_id, bytes([external_id]) * 1500)
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator)
    queue = UploadQueue()
    for external_id in (10, 11, 12):
        queue.add(external_id)
    worker = asyncio.create_task(upload_loop(ctx, queue))
    for _ in range(200):
        if len(coordinator.calls) == 3:
            break
        await asyncio.sleep(0.01)
    ctx.stop.set()
    await asyncio.wait_for(worker, 2)
    assert sorted(call[0] for call in coordinator.calls) == [10, 11, 12]


def test_scanner_finds_ready_videos_without_a_marker(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 20, b"x" * 100)
    make_video(tmp_path, 1_000_021, b"y" * 100)  # другой каталог верхнего уровня
    # скачивание не дописало metadata.json: не готово
    unfinished = item_paths(tmp_path, 22)
    unfinished.directory.mkdir(parents=True)
    unfinished.video.write_bytes(b"z")
    # уже залитое: метка с тем же sha256
    sha = make_video(tmp_path, 23, b"w" * 100)
    (item_paths(tmp_path, 23).directory / UPLOADED_NAME).write_text(
        json.dumps({"sha256": sha, "v": 2}), encoding="utf-8"
    )
    # метка от другого файла (видео скачали заново): снова в очередь
    make_video(tmp_path, 24, b"new" * 100)
    (item_paths(tmp_path, 24).directory / UPLOADED_NAME).write_text(
        json.dumps({"sha256": "0" * 64, "v": 2}), encoding="utf-8"
    )
    assert scan_unuploaded(tmp_path) == [20, 24, 1_000_021]


def test_scanner_tolerates_an_empty_or_missing_storage(tmp_path: Path) -> None:
    assert scan_unuploaded(tmp_path) == []
    assert scan_unuploaded(tmp_path / "nope") == []


async def test_rescan_queues_pending_videos(tmp_path: Path) -> None:
    make_video(tmp_path, 30, b"s" * 100)
    queue = UploadQueue()
    stop = asyncio.Event()
    task = asyncio.create_task(rescan_loop(tmp_path, queue, stop, interval_s=60))
    for _ in range(100):
        if len(queue):
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert await queue.get() == 30


async def test_download_loop_hands_completed_videos_to_the_callback() -> None:
    import agent.downloadloop as module
    from agent.downloader import DownloadContext, DownloadOutcome
    from agent.downloadq import DownloadJob, DownloadQueue

    handed: list[int] = []

    async def fake_process(ctx: object, job: DownloadJob) -> DownloadOutcome:
        return DownloadOutcome.COMPLETED if job.external_id != 2 else DownloadOutcome.FAILED

    original = module.process_download
    module.process_download = fake_process  # type: ignore[assignment]
    try:
        queue = DownloadQueue()
        stop = asyncio.Event()
        ctx = DownloadContext.__new__(DownloadContext)
        ctx.stop = stop  # type: ignore[misc]
        for item_id, external_id in ((1, 1), (2, 2)):
            await queue.put(DownloadJob(item_id=item_id, external_id=external_id, manifest_url="m"))
        worker = asyncio.create_task(download_loop(ctx, queue, on_completed=handed.append))
        await asyncio.wait_for(queue.join(), 2)
        stop.set()
        await asyncio.wait_for(worker, 2)
    finally:
        module.process_download = original  # type: ignore[assignment]
    assert handed == [1]  # только скачанное; упавшее не заливается


# --- метрики --------------------------------------------------------------------------------


def _sample(name: str, **labels: str) -> float:
    from agent.metrics import REGISTRY

    return REGISTRY.get_sample_value(name, labels) or 0.0


async def test_metrics_count_outcomes_and_only_sent_bytes(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 60, b"m" * 2000)
    ctx = make_ctx(fake, tmp_path, FakeCoordinator())
    before_up = _sample("vd_agent_uploads_total", outcome="uploaded")
    before_already = _sample("vd_agent_uploads_total", outcome="already")
    before_bytes = _sample("vd_agent_upload_bytes_total")
    await process_upload(ctx, 60)
    await process_upload(ctx, 60)  # второй раз видео уже лежит в хранилище
    assert _sample("vd_agent_uploads_total", outcome="uploaded") == before_up + 1
    assert _sample("vd_agent_uploads_total", outcome="already") == before_already + 1
    assert _sample("vd_agent_upload_bytes_total") == before_bytes + 2000  # повтор байтов не добавил
    assert _sample("vd_agent_upload_duration_seconds_count") >= 2


async def test_a_404_that_goes_away_is_a_race_not_an_unknown_file(
    fake: FakeS3, tmp_path: Path
) -> None:
    # координатор ещё не закоммитил done: первый uploads/done видит «нет такого файла»
    make_video(tmp_path, 70, b"r" * 1200)
    coordinator = FakeCoordinator()
    coordinator.errors = [CoordinatorError(404, "unknown_file", "no such file")]
    ctx = make_ctx(fake, tmp_path, coordinator, delete_local=True)
    outcome = await process_upload(ctx, 70)
    assert outcome in (UploadOutcome.UPLOADED, UploadOutcome.ALREADY)
    assert len(coordinator.calls) == 2
    assert not item_paths(tmp_path, 70).directory.exists()  # координатор подтвердил: можно удалять


def test_scanner_rechecks_files_the_coordinator_did_not_know(tmp_path: Path) -> None:
    sha = make_video(tmp_path, 71, b"u" * 100)
    marker = item_paths(tmp_path, 71).directory / UPLOADED_NAME
    marker.write_text(json.dumps({"sha256": sha, "recorded": False, "v": 2}), encoding="utf-8")
    assert scan_unuploaded(tmp_path) == [71]
    marker.write_text(json.dumps({"sha256": sha, "recorded": True, "v": 2}), encoding="utf-8")
    assert scan_unuploaded(tmp_path) == []


# --- превью (11.14) -------------------------------------------------------------------------

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body" * 20


@pytest.fixture
def thumbs(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Подменяет съёмку кадра: пишет «JPEG» вместо ffmpeg. Список: из каких видео снимали."""
    import agent.uploader as uploader

    taken: list[Path] = []

    async def fake_thumbnail(video: Path, out: Path, **_: object) -> bool:
        taken.append(video)
        await asyncio.to_thread(out.write_bytes, JPEG)
        return True

    monkeypatch.setattr(uploader, "make_thumbnail", fake_thumbnail)
    return taken


async def test_thumbnail_is_uploaded_and_reported(
    fake: FakeS3, tmp_path: Path, thumbs: list[Path]
) -> None:
    make_video(tmp_path, 80, b"t" * 2000)
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator)
    assert await process_upload(ctx, 80) is UploadOutcome.UPLOADED
    assert fake.objects["80/thumb.jpg"][0] == JPEG
    assert coordinator.thumb_keys == ["80/thumb.jpg"]
    marker = json.loads((item_paths(tmp_path, 80).directory / UPLOADED_NAME).read_text("utf-8"))
    assert marker["thumb"] == "80/thumb.jpg" and marker["v"] == 2
    assert not (item_paths(tmp_path, 80).directory / "thumb.jpg.part").exists()  # временный убран


async def test_no_second_thumbnail_for_the_same_video(
    fake: FakeS3, tmp_path: Path, thumbs: list[Path]
) -> None:
    make_video(tmp_path, 81, b"u" * 2000)
    ctx = make_ctx(fake, tmp_path, FakeCoordinator())
    await process_upload(ctx, 81)
    await process_upload(ctx, 81)  # видео и превью уже лежат в хранилище
    assert len(thumbs) == 1


async def test_a_failed_thumbnail_does_not_fail_the_upload(
    fake: FakeS3, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent.uploader as uploader

    async def no_frame(video: Path, out: Path, **_: object) -> bool:
        return False  # нет ffmpeg или файл не mp4

    monkeypatch.setattr(uploader, "make_thumbnail", no_frame)
    make_video(tmp_path, 82, b"v" * 1500)
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator)
    assert await process_upload(ctx, 82) is UploadOutcome.UPLOADED
    assert "82/thumb.jpg" not in fake.objects
    assert coordinator.thumb_keys == [None]
    marker = json.loads((item_paths(tmp_path, 82).directory / UPLOADED_NAME).read_text("utf-8"))
    assert marker["thumb"] is None and marker["v"] == 2  # не пробуем снова на каждом проходе


async def test_thumbnails_can_be_turned_off(
    fake: FakeS3, tmp_path: Path, thumbs: list[Path]
) -> None:
    make_video(tmp_path, 83, b"w" * 1500)
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator, thumbnails=False)
    assert await process_upload(ctx, 83) is UploadOutcome.UPLOADED
    assert not thumbs and coordinator.thumb_keys == [None]


async def test_a_video_uploaded_before_thumbnails_gets_one_without_resending_the_video(
    fake: FakeS3, tmp_path: Path, thumbs: list[Path]
) -> None:
    sha = make_video(tmp_path, 84, b"x" * 2500)
    # состояние «до превью»: видео в хранилище, метка старой версии (без v)
    plain = make_ctx(fake, tmp_path, FakeCoordinator(), thumbnails=False)
    await process_upload(plain, 84)
    marker = item_paths(tmp_path, 84).directory / UPLOADED_NAME
    marker.write_text(json.dumps({"sha256": sha, "recorded": True}), encoding="utf-8")
    assert scan_unuploaded(tmp_path) == [84]  # сканер ставит его в очередь за превью
    fake.requests.clear()
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator)
    assert await process_upload(ctx, 84) is UploadOutcome.ALREADY
    assert not [r for r in fake.requests if r[1] == "84/video.mp4" and r[0] != "HEAD"]
    assert coordinator.thumb_keys == ["84/thumb.jpg"]
    assert scan_unuploaded(tmp_path) == []


POSTER = bytes([0xFF, 0xD8, 0xFF, 0xE0]) + b"site-poster" * 20


def put_poster(root: Path, external_id: int, data: bytes = POSTER) -> None:
    (item_paths(root, external_id).directory / "poster.jpg").write_bytes(data)


async def test_the_site_poster_is_the_thumbnail_and_no_frame_is_taken(
    fake: FakeS3, tmp_path: Path, thumbs: list[Path]
) -> None:
    make_video(tmp_path, 90, b"p" * 2000)
    put_poster(tmp_path, 90)
    coordinator = FakeCoordinator()
    ctx = make_ctx(fake, tmp_path, coordinator)
    assert await process_upload(ctx, 90) is UploadOutcome.UPLOADED
    assert fake.objects["90/thumb.jpg"] == (POSTER, {"source": "poster"})
    assert not thumbs  # ffmpeg не понадобился
    assert coordinator.thumb_keys == ["90/thumb.jpg"]


async def test_the_poster_keeps_its_own_image_type(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 91, b"q" * 1500)
    png = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) + b"png" * 30
    put_poster(tmp_path, 91, png)
    sent: list[str] = []
    original = fake.handle

    def spy(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path.endswith("91/thumb.jpg"):
            sent.append(request.headers["content-type"])
        return original(request)

    s3 = S3Client(
        CFG, httpx.AsyncClient(transport=httpx.MockTransport(spy)), part_size=1000, backoff_s=0
    )
    ctx = UploadContext(
        client=FakeCoordinator(), s3=s3, storage=tmp_path, stop=asyncio.Event(), pause=no_pause
    )  # type: ignore[arg-type]
    await process_upload(ctx, 91)
    assert sent == ["image/png"]


async def test_something_that_is_not_an_image_falls_back_to_the_frame(
    fake: FakeS3, tmp_path: Path, thumbs: list[Path]
) -> None:
    make_video(tmp_path, 92, b"r" * 1500)
    put_poster(tmp_path, 92, b"<html>login page</html>")
    ctx = make_ctx(fake, tmp_path, FakeCoordinator())
    await process_upload(ctx, 92)
    assert fake.objects["92/thumb.jpg"][1] == {"source": "frame"}
    assert len(thumbs) == 1


async def test_a_poster_that_appears_later_replaces_an_earlier_frame_once(
    fake: FakeS3, tmp_path: Path, thumbs: list[Path]
) -> None:
    make_video(tmp_path, 93, b"s" * 2000)
    ctx = make_ctx(fake, tmp_path, FakeCoordinator())
    await process_upload(ctx, 93)  # сначала кадр
    assert fake.objects["93/thumb.jpg"][1] == {"source": "frame"}
    put_poster(tmp_path, 93)
    await process_upload(ctx, 93)  # видео уже в хранилище, а превью заменилось на постер
    assert fake.objects["93/thumb.jpg"] == (POSTER, {"source": "poster"})
    fake.requests.clear()
    await process_upload(ctx, 93)  # и больше не перезаливается
    assert not [r for r in fake.requests if r[0] == "PUT" and r[1].endswith("thumb.jpg")]


async def test_the_poster_is_removed_with_the_local_copy(fake: FakeS3, tmp_path: Path) -> None:
    make_video(tmp_path, 94, b"t" * 1500)
    put_poster(tmp_path, 94)
    ctx = make_ctx(fake, tmp_path, FakeCoordinator(), delete_local=True)
    await process_upload(ctx, 94)
    assert not item_paths(tmp_path, 94).directory.exists()


# --- остатки от времён, когда удаление копий было выключено (11.21) -------------------------


async def test_leftovers_are_queued_checked_in_the_storage_and_removed(
    fake: FakeS3, tmp_path: Path
) -> None:
    make_video(tmp_path, 95, b"l" * 2000)
    # залито, пока удаление было выключено: в хранилище есть, на томе осталось, метка стоит
    await process_upload(make_ctx(fake, tmp_path, FakeCoordinator()), 95)
    assert item_paths(tmp_path, 95).video.exists()
    assert scan_unuploaded(tmp_path) == []  # обычный проход его не трогает
    assert scan_unuploaded(tmp_path, leftovers=True) == [95]  # при включённом удалении да
    fake.requests.clear()
    ctx = make_ctx(fake, tmp_path, FakeCoordinator(), delete_local=True)
    assert await process_upload(ctx, 95) is UploadOutcome.ALREADY
    assert not item_paths(tmp_path, 95).directory.exists()  # локальная копия стёрта
    assert not [
        r for r in fake.requests if r[1] == "95/video.mp4" and r[0] != "HEAD"
    ]  # без повторной отправки
    assert scan_unuploaded(tmp_path, leftovers=True) == []


async def test_a_leftover_is_kept_if_the_storage_does_not_have_it(
    fake: FakeS3, tmp_path: Path
) -> None:
    make_video(tmp_path, 96, b"m" * 2000)
    await process_upload(make_ctx(fake, tmp_path, FakeCoordinator()), 96)
    fake.objects.clear()  # хранилище потеряло данные: локальная копия единственная
    ctx = make_ctx(fake, tmp_path, FakeCoordinator(), delete_local=True)
    # видео перезаливается из локальной копии и только потом стирается: копия не пропадает
    assert await process_upload(ctx, 96) is UploadOutcome.UPLOADED
    assert fake.objects["96/video.mp4"][0] == b"m" * 2000
