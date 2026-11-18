import asyncio
import random
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest
from agent.blockproc import BlockContext, BlockOutcome, process_block
from agent.client import ConflictError, TransientError, UnauthorizedError
from agent.downloadq import DownloadQueue
from agent.heartbeat import AgentState
from agent.ratelimit import RateLimiter
from agent.target import TargetClient, TargetNotAllowedError
from shared.protocol import ChunkLease, ItemResult, OkResponse, ProgressResponse
from shared.statuses import ItemStatus

BASE = "http://mock:8001"
UUID = "50f6f033-8fc8-abd6-0000-000000000010"
PLAYLIST = "#EXTM3U\n#EXT-X-VERSION:6\n"
PAGE = (
    "<html><head><title>Урок &amp; тест</title>"
    f'<link rel="alternate" href="{BASE}/{UUID}/master.m3u8">'
    f'<meta name="twitter:image" content="{BASE}/posters/{UUID}/poster.jpg"></head></html>'
)

Reply = httpx.Response | Exception
Script = Callable[[int, str], Reply]


def chunk(start: int = 0, end: int = 99, next_id: int | None = None) -> ChunkLease:
    return ChunkLease(
        chunk_id=5,
        start=start,
        end=end,
        next_id=start if next_id is None else next_id,
        lease_until=datetime(2030, 1, 1, tzinfo=UTC),
    )


class Coordinator:
    """Двойник координатора: принимает progress, complete и fail, может отвечать ошибками."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[ItemResult], int]] = []
        self.completed: list[int] = []
        self.failed: list[tuple[int, str]] = []
        self.progress_error: Exception | None = None
        self.complete_error: Exception | None = None

    async def progress(
        self, chunk_id: int, results: list[ItemResult], next_id: int
    ) -> ProgressResponse:
        if self.progress_error is not None:
            raise self.progress_error
        self.calls.append((list(results), next_id))
        return ProgressResponse()

    async def complete(self, chunk_id: int) -> OkResponse:
        if self.complete_error is not None:
            raise self.complete_error
        self.completed.append(chunk_id)
        return OkResponse()

    async def fail(self, chunk_id: int, reason: str, *, cancelled: bool = False) -> OkResponse:
        self.failed.append((chunk_id, reason))
        self.cancelled_flags = [*getattr(self, "cancelled_flags", []), cancelled]
        return OkResponse()

    @property
    def results(self) -> dict[int, ItemResult]:
        return {r.external_id: r for batch, _ in self.calls for r in batch}

    @property
    def boundary(self) -> int | None:
        return self.calls[-1][1] if self.calls else None


class Harness:
    def __init__(
        self, script: Script, *, threads: int = 8, delay: float = 0.002, **ctx_kwargs: object
    ) -> None:
        self.script = script
        self.delay = delay
        self.requests: list[str] = []
        self.active = 0
        self.max_active = 0
        self.coordinator = Coordinator()
        self.stop = asyncio.Event()
        self.state = AgentState(threads=threads)
        self.pauses: list[float] = []
        self.limiter = RateLimiter(lambda: 1000.0)

        async def pause(stop: asyncio.Event, seconds: float) -> bool:
            self.pauses.append(seconds)
            await asyncio.sleep(0)
            return stop.is_set()

        async def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request.url.path)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                await asyncio.sleep(self.delay)
                parts = request.url.path.strip("/").split("/")
                kind = "manifest" if parts[-1] == "master.m3u8" else "page"
                reply = self.script(int(parts[0]), kind)
                if isinstance(reply, Exception):
                    raise reply
                return reply
            finally:
                self.active -= 1

        self.http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        )
        self.ctx = BlockContext(
            client=self.coordinator,  # type: ignore[arg-type]
            target=TargetClient(self.http, limiter=self.limiter),
            limiter=self.limiter,
            state=self.state,
            base_url=BASE,
            stop=self.stop,
            pause=pause,
            rng=random.Random(1),
            **ctx_kwargs,  # type: ignore[arg-type]
        )

    async def run(self, block: ChunkLease | None = None) -> BlockOutcome:
        return await asyncio.wait_for(process_block(self.ctx, block or chunk()), timeout=10)

    def manifest_requests(self, external_id: int) -> int:
        return self.requests.count(f"/{external_id}/master.m3u8")


def all_missing(_: int, kind: str) -> Reply:
    return httpx.Response(404)


# --- обычный ход ----------------------------------------------------------------------------


async def test_a_block_of_missing_videos_is_checked_reported_and_completed() -> None:
    h = Harness(all_missing)
    assert await h.run() is BlockOutcome.COMPLETED
    assert sorted(h.coordinator.results) == list(range(100))
    assert all(
        r.status is ItemStatus.NOT_FOUND and r.http_status == 404
        for r in h.coordinator.results.values()
    )
    assert h.coordinator.boundary == 100  # граница дошла до конца блока
    assert h.coordinator.completed == [5]
    assert h.coordinator.failed == []


async def test_each_id_is_checked_by_its_manifest_exactly_once() -> None:
    h = Harness(all_missing)
    await h.run()
    assert sorted(h.requests) == sorted(f"/{i}/master.m3u8" for i in range(100))


async def test_a_found_video_is_enriched_from_its_page() -> None:
    def script(external_id: int, kind: str) -> Reply:
        if external_id != 7:
            return httpx.Response(404)
        return httpx.Response(200, text=PLAYLIST if kind == "manifest" else PAGE)

    h = Harness(script)
    await h.run(chunk(0, 9))
    found = h.coordinator.results[7]
    assert found.status is ItemStatus.FOUND and found.http_status == 200
    assert found.title == "Урок & тест"
    assert found.page_url == f"{BASE}/7"
    assert found.file_url == f"{BASE}/{UUID}/master.m3u8"  # адрес из страницы
    assert found.poster_url == f"{BASE}/posters/{UUID}/poster.jpg"  # постер из страницы


async def test_found_videos_are_queued_for_download_after_their_batch_is_delivered() -> None:
    def script(external_id: int, kind: str) -> Reply:
        if external_id not in (3, 7):
            return httpx.Response(404)
        return httpx.Response(200, text=PLAYLIST if kind == "manifest" else PAGE)

    h = Harness(script)
    h.ctx.downloads = DownloadQueue(10)
    answer = ProgressResponse(item_ids={3: 903, 7: 907})

    async def progress(chunk_id: int, results: list[ItemResult], next_id: int) -> ProgressResponse:
        return answer

    h.coordinator.progress = progress  # type: ignore[method-assign]
    await h.run(chunk(0, 9))
    queued = [await h.ctx.downloads.get() for _ in range(len(h.ctx.downloads))]
    assert sorted((j.item_id, j.external_id) for j in queued) == [(903, 3), (907, 7)]
    assert all(j.manifest_url == f"{BASE}/{UUID}/master.m3u8" for j in queued)
    assert all(j.title == "Урок & тест" for j in queued)


async def test_without_a_download_queue_found_videos_are_only_reported() -> None:
    h = Harness(lambda *_: httpx.Response(200, text=PLAYLIST))
    assert await h.run(chunk(0, 2)) is BlockOutcome.COMPLETED


async def test_a_found_video_without_a_readable_page_is_still_reported() -> None:
    def script(external_id: int, kind: str) -> Reply:
        if kind == "manifest":
            return httpx.Response(200, text=PLAYLIST)
        return httpx.Response(404)

    h = Harness(script)
    await h.run(chunk(0, 2))
    found = h.coordinator.results[1]
    assert found.status is ItemStatus.FOUND and found.title is None
    assert found.file_url == f"{BASE}/1/master.m3u8"  # запасной адрес: по числовому id


async def test_a_found_video_whose_page_keeps_failing_is_kept_without_a_title() -> None:
    def script(external_id: int, kind: str) -> Reply:
        if kind == "manifest":
            return httpx.Response(200, text=PLAYLIST)
        return httpx.Response(503)

    h = Harness(script)
    assert await h.run(chunk(0, 1)) is BlockOutcome.COMPLETED
    assert h.coordinator.results[0].status is ItemStatus.FOUND
    assert h.coordinator.results[0].title is None


async def test_a_title_with_control_characters_reaches_the_report_clean() -> None:
    page = "<title>Видео\x00 с\x1b нулём</title>"

    def script(external_id: int, kind: str) -> Reply:
        return httpx.Response(200, text=PLAYLIST if kind == "manifest" else page)

    h = Harness(script)
    await h.run(chunk(0, 0))
    assert h.coordinator.results[0].title == "Видео с нулём"


async def test_forbidden_and_unauthorized_are_forbidden_and_never_retried() -> None:
    def script(external_id: int, kind: str) -> Reply:
        return httpx.Response(403 if external_id % 2 else 401)

    h = Harness(script)
    assert await h.run(chunk(0, 9)) is BlockOutcome.COMPLETED
    assert all(r.status is ItemStatus.FORBIDDEN for r in h.coordinator.results.values())
    assert all(h.manifest_requests(i) == 1 for i in range(10))  # без повторов и обходов
    assert h.pauses == []


# --- параллелизм ----------------------------------------------------------------------------


@pytest.mark.parametrize("threads", [1, 3, 16])
async def test_no_more_checks_than_threads_run_at_once(threads: int) -> None:
    h = Harness(all_missing, threads=threads)
    await h.run(chunk(0, 59))
    assert h.max_active <= threads
    if threads > 1:
        assert h.max_active > 1  # параллельность действительно используется


async def test_a_block_much_larger_than_threads_does_not_start_all_checks_at_once() -> None:
    h = Harness(all_missing, threads=4)
    await h.run(chunk(0, 499))
    assert h.max_active <= 4
    assert len(h.coordinator.results) == 500


# --- временные сбои -------------------------------------------------------------------------


async def test_a_temporary_server_error_is_retried_with_a_pause() -> None:
    attempts = {"n": 0}

    def script(external_id: int, kind: str) -> Reply:
        attempts["n"] += 1
        return httpx.Response(503) if attempts["n"] < 3 else httpx.Response(404)

    h = Harness(script)
    await h.run(chunk(0, 0))
    assert h.coordinator.results[0].status is ItemStatus.NOT_FOUND
    assert len(h.pauses) == 2 and h.pauses[1] > h.pauses[0]  # паузы растут


async def test_when_retries_run_out_the_id_is_failed_with_the_last_status() -> None:
    h = Harness(lambda i, k: httpx.Response(503))
    assert await h.run(chunk(0, 0)) is BlockOutcome.COMPLETED
    result = h.coordinator.results[0]
    assert result.status is ItemStatus.FAILED and result.http_status == 503
    assert result.error and "503" in result.error
    assert h.manifest_requests(0) == 4  # MAX_ATTEMPTS


async def test_a_429_pauses_all_requests_by_the_time_the_server_asks_for() -> None:
    calls = {"n": 0}
    paused: list[float] = []

    def script(external_id: int, kind: str) -> Reply:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "7"})
        return httpx.Response(404)

    h = Harness(script)
    h.limiter.pause_for = lambda seconds: paused.append(seconds)  # type: ignore[method-assign]
    await h.run(chunk(0, 0))
    assert paused == [7.0]
    assert h.coordinator.results[0].status is ItemStatus.NOT_FOUND


async def test_network_errors_are_retried_and_end_as_failed_without_a_status() -> None:
    h = Harness(lambda i, k: httpx.ConnectError("refused"))
    await h.run(chunk(0, 0))
    result = h.coordinator.results[0]
    assert result.status is ItemStatus.FAILED and result.http_status is None
    assert h.manifest_requests(0) == 4


async def test_a_network_error_that_goes_away_gives_a_normal_result() -> None:
    calls = {"n": 0}

    def script(external_id: int, kind: str) -> Reply:
        calls["n"] += 1
        return httpx.ReadTimeout("slow") if calls["n"] == 1 else httpx.Response(404)

    h = Harness(script)
    await h.run(chunk(0, 0))
    assert h.coordinator.results[0].status is ItemStatus.NOT_FOUND


# --- продолжение, остановка, отмена ---------------------------------------------------------


async def test_a_resumed_block_checks_only_the_ids_from_the_saved_position() -> None:
    h = Harness(all_missing)
    assert await h.run(chunk(0, 99, next_id=60)) is BlockOutcome.COMPLETED
    assert sorted(h.coordinator.results) == list(range(60, 100))
    assert h.coordinator.boundary == 100


async def test_stopping_the_agent_leaves_the_block_with_a_gapless_boundary() -> None:
    h = Harness(all_missing, threads=2)

    def script(external_id: int, kind: str) -> Reply:
        if external_id == 20:
            h.stop.set()  # агента останавливают посреди блока
        return httpx.Response(404)

    h.script = script
    outcome = await h.run(chunk(0, 99))
    assert outcome is BlockOutcome.STOPPED
    assert h.coordinator.completed == [] and h.coordinator.failed == []  # блок остаётся за агентом
    boundary = h.coordinator.boundary
    assert boundary is not None and 20 <= boundary < 100
    assert set(range(boundary)) <= set(h.coordinator.results)  # всё до границы доставлено
    assert len(h.requests) < 100  # остаток блока не проверялся


async def test_a_stop_before_the_start_sends_nothing_and_checks_nothing() -> None:
    h = Harness(all_missing)
    h.stop.set()
    assert await h.run() is BlockOutcome.STOPPED
    assert h.requests == [] and h.coordinator.completed == []


async def test_a_cancel_command_drops_the_block_and_hands_it_back() -> None:
    h = Harness(all_missing, threads=2)

    def script(external_id: int, kind: str) -> Reply:
        if external_id == 10:
            h.state.cancel_requested = True  # пришёл heartbeat с командой cancel
        return httpx.Response(404)

    h.script = script
    outcome = await h.run(chunk(0, 99))
    assert outcome is BlockOutcome.CANCELLED
    assert h.coordinator.completed == []
    assert h.coordinator.failed == [(5, "cancelled by the coordinator")]
    assert h.coordinator.boundary is not None and h.coordinator.boundary < 100


# --- отказы координатора --------------------------------------------------------------------


async def test_a_lost_block_ends_quietly_without_complete_or_fail() -> None:
    h = Harness(all_missing)
    h.coordinator.progress_error = ConflictError(409, "chunk_not_owned", "gone")
    assert await h.run(chunk(0, 19)) is BlockOutcome.LOST
    assert h.coordinator.completed == [] and h.coordinator.failed == []


async def test_a_block_lost_at_complete_is_reported_as_lost() -> None:
    h = Harness(all_missing)
    h.coordinator.complete_error = ConflictError(409, "chunk_not_owned", "gone")
    assert await h.run(chunk(0, 4)) is BlockOutcome.LOST


async def test_complete_that_the_coordinator_finds_premature_aborts_the_block_but_keeps_it() -> (
    None
):
    h = Harness(all_missing)
    h.coordinator.complete_error = ConflictError(409, "chunk_incomplete", "next_id is behind")
    assert await h.run(chunk(0, 4)) is BlockOutcome.ABORTED


async def test_a_rejected_token_aborts_the_block_but_keeps_it() -> None:
    h = Harness(all_missing)
    h.coordinator.progress_error = UnauthorizedError(401, "invalid_token", "invalid token")
    assert await h.run(chunk(0, 19)) is BlockOutcome.ABORTED
    assert h.coordinator.completed == []


async def test_an_unreachable_coordinator_aborts_the_block_after_the_results_could_not_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr("agent.buffer.asyncio.sleep", no_sleep)
    h = Harness(all_missing)
    h.coordinator.progress_error = TransientError("down")
    assert await h.run(chunk(0, 9)) is BlockOutcome.ABORTED
    assert h.coordinator.completed == []


async def test_progress_goes_out_during_a_long_block_not_only_at_the_end() -> None:
    h = Harness(all_missing, flush_count=10, flush_seconds=60.0)
    await h.run(chunk(0, 99))
    assert len(h.coordinator.calls) >= 5
    boundaries = [boundary for _, boundary in h.coordinator.calls]
    assert boundaries == sorted(boundaries) and boundaries[-1] == 100


# --- защита ---------------------------------------------------------------------------------


async def test_a_target_outside_the_allowed_hosts_stops_the_block_loudly() -> None:
    h = Harness(all_missing)
    h.ctx.base_url = "https://kinescope.io"
    with pytest.raises(ExceptionGroup) as info:
        await h.run(chunk(0, 3))
    assert info.group_contains(TargetNotAllowedError)
    assert h.requests == []
    assert h.coordinator.completed == []


# --- повторы: формула паузы и Retry-After (5.19) --------------------------------------------


@pytest.mark.parametrize(
    ("attempt", "low", "high"),
    [
        (0, 0.5, 0.625),
        (1, 1.0, 1.25),
        (2, 2.0, 2.5),
        (5, 16.0, 20.0),
        (6, 30.0, 37.5),
        (20, 30.0, 37.5),
    ],
)
async def test_the_backoff_doubles_with_jitter_and_stops_at_the_cap(
    attempt: int, low: float, high: float
) -> None:
    h = Harness(all_missing)
    delays = {h.ctx.backoff(attempt) for _ in range(40)}
    assert all(low <= d <= high for d in delays)
    assert len(delays) > 1  # джиттер разный: агенты не повторяют запросы одновременно


async def test_5xx_is_retried_with_growing_pauses_and_then_succeeds() -> None:
    calls = {"n": 0}

    def script(external_id: int, kind: str) -> Reply:
        calls["n"] += 1
        return httpx.Response(503) if calls["n"] <= 2 else httpx.Response(404)

    h = Harness(script)
    await h.run(chunk(0, 0))
    assert h.coordinator.results[0].status is ItemStatus.NOT_FOUND
    assert len(h.pauses) == 2
    assert 0.5 <= h.pauses[0] <= 0.625
    assert 1.0 <= h.pauses[1] <= 1.25


async def test_a_5xx_with_retry_after_waits_exactly_as_asked() -> None:
    calls = {"n": 0}

    def script(external_id: int, kind: str) -> Reply:
        calls["n"] += 1
        return (
            httpx.Response(503, headers={"retry-after": "3"})
            if calls["n"] == 1
            else httpx.Response(404)
        )

    h = Harness(script)
    await h.run(chunk(0, 0))
    assert h.pauses == [3.0]


async def test_the_pause_before_the_last_attempt_is_not_taken_after_it() -> None:
    h = Harness(lambda i, k: httpx.Response(503))
    await h.run(chunk(0, 0))
    assert len(h.pauses) == 3  # 4 попыток: пауза между ними, а после последней не ждём


# --- смена потоков на ходу (5.23) -----------------------------------------------------------


async def test_more_threads_from_a_heartbeat_speed_up_the_block_that_is_already_running() -> None:
    h = Harness(all_missing, threads=2, delay=0.02)
    task = asyncio.create_task(h.run(chunk(0, 119)))
    await asyncio.sleep(0.15)
    before = h.max_active
    h.state.threads = 12  # как после heartbeat с новым значением
    await asyncio.sleep(0.15)
    assert before == 2
    assert h.max_active > 2
    assert h.max_active <= 12
    assert await task is BlockOutcome.COMPLETED


async def test_fewer_threads_from_a_heartbeat_take_effect_in_the_running_block() -> None:
    h = Harness(all_missing, threads=10, delay=0.02)
    task = asyncio.create_task(h.run(chunk(0, 159)))
    await asyncio.sleep(0.1)
    assert h.max_active > 3
    h.state.threads = 2
    await asyncio.sleep(0.15)  # идущие проверки заканчиваются, новые берутся по двое
    h.max_active = h.active  # дальше считаем заново
    await asyncio.sleep(0.15)
    assert h.max_active <= 2
    assert await task is BlockOutcome.COMPLETED


async def test_the_cancel_hand_back_says_it_is_a_cancellation_not_a_failure() -> None:
    h = Harness(all_missing, threads=2)

    def script(external_id: int, kind: str) -> Reply:
        if external_id == 5:
            h.state.cancel_requested = True
        return httpx.Response(404)

    h.script = script
    await h.run(chunk(0, 99))
    assert h.coordinator.cancelled_flags == [True]  # type: ignore[attr-defined]


async def test_a_stale_cancel_flag_from_the_previous_block_does_not_cancel_the_next_one() -> None:
    h = Harness(all_missing)
    h.state.cancel_requested = True  # флаг остался от прошлого блока: heartbeat ещё не сбросил
    assert await h.run(chunk(0, 19)) is BlockOutcome.COMPLETED
    assert h.coordinator.failed == []
    assert h.state.cancel_requested is False
