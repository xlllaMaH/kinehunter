import asyncio

import pytest
from agent.ratelimit import (
    AIMD_MIN_RPS,
    DECREASE_COOLDOWN_S,
    HARD_MAX_RPS,
    INITIAL_RPS,
    MIN_RPS,
    RateLimiter,
    ShareLimiter,
)
from shared.config import rps_ceiling


class FakeTime:
    """Время без ожидания: sleep двигает часы, а не засыпает по-настоящему."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


def limiter_for(
    rate: float | None,
    fake: FakeTime,
    burst_seconds: float = 1.0,
    box: list[float | None] | None = None,
) -> RateLimiter:
    source = box if box is not None else [rate]
    return RateLimiter(
        lambda: source[0], burst_seconds=burst_seconds, clock=fake.clock, sleep=fake.sleep
    )


async def spend(limiter: RateLimiter, count: int) -> None:
    for _ in range(count):
        await limiter.acquire()


# --- скорость -------------------------------------------------------------------------------


async def test_requests_are_spaced_by_the_rate() -> None:
    fake = FakeTime()
    limiter = limiter_for(10.0, fake)
    started = fake.now
    await spend(limiter, 30)
    # 10 запросов в секунду, бакет на секунду вперёд: 30 запросов занимают около 2 секунд
    assert 1.9 <= fake.now - started <= 2.1


async def test_the_first_requests_use_the_full_bucket_without_waiting() -> None:
    fake = FakeTime()
    limiter = limiter_for(8.0, fake)
    await spend(limiter, 8)
    assert fake.sleeps == []  # запас на секунду работы
    await limiter.acquire()
    assert len(fake.sleeps) == 1  # девятый ждёт


async def test_a_slow_rate_waits_the_gap_between_requests() -> None:
    fake = FakeTime()
    limiter = limiter_for(0.5, fake)  # один запрос в 2 секунды
    await limiter.acquire()
    await limiter.acquire()
    assert fake.sleeps == [pytest.approx(2.0)]


async def test_idle_time_refills_the_bucket_only_up_to_its_capacity() -> None:
    fake = FakeTime()
    limiter = limiter_for(5.0, fake)
    await spend(limiter, 5)
    fake.now += 3600  # час простоя
    await spend(limiter, 5)
    assert fake.sleeps == []  # пять из бакета
    await limiter.acquire()
    assert fake.sleeps  # но не больше: шестой уже ждёт


# --- изменение и пределы скорости -----------------------------------------------------------


async def test_a_new_quota_applies_at_once() -> None:
    fake = FakeTime()
    box: list[float | None] = [2.0]
    limiter = limiter_for(None, fake, box=box)
    await spend(limiter, 2)
    started = fake.now
    box[0] = 20.0
    await spend(limiter, 20)
    assert fake.now - started < 1.2  # 20 запросов уже на скорости 20, а не 2


async def test_an_unknown_quota_means_the_cautious_start_rate() -> None:
    limiter = limiter_for(None, FakeTime())
    assert limiter.current_rate() == INITIAL_RPS


async def test_the_ceiling_of_a_real_host_is_lower_than_the_mock_one() -> None:
    limiter = RateLimiter(lambda: 1e6, ceiling=rps_ceiling("https://kinescope.io/"))
    assert limiter.current_rate() == 50.0
    assert RateLimiter(lambda: 30.0, ceiling=50.0).current_rate() == 30.0
    # ни одна настройка потолка не поднимает выше зашитого в код
    assert RateLimiter(lambda: 1e6, ceiling=1e6).current_rate() == HARD_MAX_RPS


async def test_no_quota_can_exceed_the_hard_ceiling() -> None:
    for quota in (HARD_MAX_RPS + 1, 1000.0, 1e9, float("inf")):
        assert limiter_for(quota, FakeTime()).current_rate() == HARD_MAX_RPS


@pytest.mark.parametrize("quota", [0.0, -5.0, 0.0001])
async def test_a_tiny_or_broken_quota_does_not_freeze_the_agent(quota: float) -> None:
    assert limiter_for(quota, FakeTime()).current_rate() == MIN_RPS


async def test_a_nan_quota_is_treated_as_unknown() -> None:
    assert limiter_for(float("nan"), FakeTime()).current_rate() == INITIAL_RPS


# --- пауза ----------------------------------------------------------------------------------


async def test_pause_for_blocks_everything_for_that_long() -> None:
    fake = FakeTime()
    limiter = limiter_for(100.0, fake)
    limiter.pause_for(7.0)
    started = fake.now
    await limiter.acquire()
    assert fake.now - started >= 7.0


async def test_the_longest_pause_wins_and_a_zero_pause_does_nothing() -> None:
    fake = FakeTime()
    limiter = limiter_for(100.0, fake)
    limiter.pause_for(10.0)
    limiter.pause_for(2.0)
    limiter.pause_for(0.0)
    limiter.pause_for(-5.0)
    started = fake.now
    await limiter.acquire()
    assert 10.0 <= fake.now - started < 10.1


# --- очередь и отмена -----------------------------------------------------------------------


async def test_waiters_are_served_in_arrival_order() -> None:
    fake = FakeTime()
    limiter = limiter_for(1.0, fake)
    await limiter.acquire()  # бакет пуст
    order: list[int] = []

    async def worker(index: int) -> None:
        await limiter.acquire()
        order.append(index)

    tasks = [asyncio.create_task(worker(i)) for i in range(5)]
    await asyncio.gather(*tasks)
    assert order == [0, 1, 2, 3, 4]


async def test_a_cancelled_waiter_does_not_break_the_others() -> None:
    limiter = RateLimiter(lambda: 2.0)  # настоящие часы: ждать по полсекунды
    await spend(limiter, 2)
    waiting = asyncio.create_task(limiter.acquire())
    await asyncio.sleep(0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await asyncio.wait_for(limiter.acquire(), timeout=2)  # лимитер жив и не заблокирован


async def test_real_time_rate_is_close_to_the_quota() -> None:
    import time

    limiter = RateLimiter(lambda: 40.0, burst_seconds=0.1)
    started = time.monotonic()
    await spend(limiter, 20)
    elapsed = time.monotonic() - started
    assert 0.3 <= elapsed <= 1.2  # около 20/40 = 0,5 с за вычетом стартового запаса


# --- AIMD для настоящего сайта --------------------------------------------------------------


def adaptive_limiter(fake: FakeTime, quota: float | None = 1000.0, ceiling: float = 50.0):  # type: ignore[no-untyped-def]
    return RateLimiter(
        lambda: quota,
        ceiling=ceiling,
        adaptive=True,
        clock=fake.clock,
        sleep=fake.sleep,
    )


def test_aimd_starts_slowly_whatever_the_quota_is() -> None:
    limiter = adaptive_limiter(FakeTime())
    assert limiter.current_rate() == INITIAL_RPS == limiter.aimd_rate


def test_aimd_grows_while_the_target_answers_and_stops_at_the_ceiling() -> None:
    limiter = adaptive_limiter(FakeTime(), ceiling=8.0)
    previous = limiter.current_rate()
    for _ in range(20):
        limiter.report(200)
        assert limiter.current_rate() >= previous
        previous = limiter.current_rate()
    assert previous > INITIAL_RPS
    for _ in range(5000):
        limiter.report(404)  # 404 тоже «цель отвечает»
    assert limiter.current_rate() == 8.0


def test_growth_is_about_one_increase_step_per_second_of_traffic() -> None:
    limiter = adaptive_limiter(FakeTime())
    for _ in range(int(INITIAL_RPS)):  # за секунду при темпе ~5 приходит ~5 ответов
        limiter.report(200)
    assert limiter.aimd_rate == pytest.approx(INITIAL_RPS + 0.5, abs=0.05)


@pytest.mark.parametrize("status", [429, 500, 503, None])
def test_overload_halves_the_rate(status: int | None) -> None:
    limiter = adaptive_limiter(FakeTime())
    limiter.report(status)
    assert limiter.aimd_rate == INITIAL_RPS / 2


def test_a_burst_of_errors_halves_only_once_per_cooldown() -> None:
    fake = FakeTime()
    limiter = adaptive_limiter(fake)
    for _ in range(10):
        limiter.report(429)
    assert limiter.aimd_rate == INITIAL_RPS / 2
    fake.now += DECREASE_COOLDOWN_S
    limiter.report(503)
    assert limiter.aimd_rate == INITIAL_RPS / 4


def test_the_rate_never_falls_below_the_floor() -> None:
    fake = FakeTime()
    limiter = adaptive_limiter(fake)
    for _ in range(30):
        fake.now += DECREASE_COOLDOWN_S
        limiter.report(429)
    assert limiter.aimd_rate == AIMD_MIN_RPS


def test_forbidden_and_other_client_errors_do_not_slow_the_rate_down() -> None:
    limiter = adaptive_limiter(FakeTime())
    for status in (401, 403, 404, 410):
        limiter.report(status)
    assert limiter.aimd_rate > INITIAL_RPS


def test_the_quota_still_caps_the_rate_below_aimd() -> None:
    limiter = adaptive_limiter(FakeTime(), quota=2.0)
    assert limiter.current_rate() == 2.0


def test_without_adaptive_mode_reports_change_nothing() -> None:
    limiter = RateLimiter(lambda: 30.0)
    limiter.report(429)
    limiter.report(200)
    assert limiter.current_rate() == 30.0


# --- доля для файлов (5.17) -----------------------------------------------------------------


def shared_limiters(fake: FakeTime, rate: float, share: float) -> tuple[RateLimiter, ShareLimiter]:
    pages = limiter_for(rate, fake)
    files = ShareLimiter(pages, share, clock=fake.clock, sleep=fake.sleep)
    return pages, files


async def test_files_alone_use_the_whole_rate_when_the_pages_are_idle() -> None:
    fake = FakeTime()
    _, files = shared_limiters(fake, 10.0, 0.3)
    started = fake.now
    await spend(files, 30)  # страниц нет: доля не нужна, как у обычного лимитера на 10 RPS
    assert 1.9 <= fake.now - started <= 2.1


async def test_files_are_held_to_their_share_while_pages_are_active() -> None:
    fake = FakeTime()
    pages, files = shared_limiters(fake, 10.0, 0.3)  # файлам 3 запроса в секунду
    started = fake.now
    finished: dict[str, float] = {}

    async def run_files() -> None:
        await spend(files, 30)
        finished["files"] = fake.now - started

    await asyncio.gather(spend(pages, 150), run_files())
    # бакет на секунду вперёд (3), остальные 27 по 3 в секунду: около 9 секунд, а не 2-3
    assert 8.0 <= finished["files"] <= 11.0


async def test_files_get_the_whole_rate_once_the_pages_have_been_quiet_for_a_while() -> None:
    fake = FakeTime()
    pages, files = shared_limiters(fake, 10.0, 0.3)
    await pages.acquire()
    assert files.current_rate() == pytest.approx(3.0)  # страницы только что просили
    fake.now += ShareLimiter.IDLE_S + 0.5
    assert files.current_rate() == pytest.approx(10.0)  # блок закончился: доля снята
    await pages.acquire()
    assert files.current_rate() == pytest.approx(3.0)  # страницы вернулись: доля снова действует


async def test_file_requests_do_not_count_as_a_demand_of_the_pages() -> None:
    fake = FakeTime()
    pages, files = shared_limiters(fake, 10.0, 0.3)
    await spend(files, 5)
    assert pages.primary_idle_for() == float("inf")  # страниц не было вовсе


async def test_pages_alone_use_the_whole_rate_when_there_are_no_files() -> None:
    fake = FakeTime()
    pages, _ = shared_limiters(fake, 10.0, 0.3)
    started = fake.now
    await spend(pages, 30)
    assert 1.9 <= fake.now - started <= 2.1  # как без доли: файлы ничего не отняли


async def test_together_pages_and_files_never_exceed_the_total_rate() -> None:
    fake = FakeTime()
    pages, files = shared_limiters(fake, 10.0, 0.3)
    started = fake.now

    async def run(limiter: RateLimiter | ShareLimiter, count: int) -> None:
        await spend(limiter, count)

    await asyncio.gather(run(pages, 40), run(files, 20))
    elapsed = fake.now - started
    assert 60 / 10.0 - 1.1 <= elapsed <= 60 / 10.0 + 1.1  # 60 запросов при общих 10 в секунду


async def test_the_share_follows_the_quota_when_it_changes() -> None:
    fake = FakeTime()
    box: list[float | None] = [10.0]
    pages = limiter_for(None, fake, box=box)
    files = ShareLimiter(pages, 0.5, clock=fake.clock, sleep=fake.sleep)
    await pages.acquire()  # идёт проверка id: доля действует
    assert files.current_rate() == pytest.approx(5.0)
    box[0] = 20.0
    assert files.current_rate() == pytest.approx(10.0)


async def test_a_request_for_a_pause_and_the_results_go_to_the_shared_limiter() -> None:
    fake = FakeTime()
    pages, files = shared_limiters(fake, 100.0, 1.0)
    files.pause_for(3.0)
    started = fake.now
    await pages.acquire()  # пауза файлов остановила и страницы: цель одна
    assert fake.now - started >= 2.9
    assert files.report is not None


async def test_the_files_results_adjust_the_shared_aimd_rate() -> None:
    fake = FakeTime()
    pages = RateLimiter(lambda: 100.0, adaptive=True, clock=fake.clock, sleep=fake.sleep)
    files = ShareLimiter(pages, 0.5, clock=fake.clock, sleep=fake.sleep)
    before = pages.aimd_rate
    files.report(429)
    assert pages.aimd_rate == pytest.approx(before * 0.5)


@pytest.mark.parametrize("share", [0, -0.1, 1.1])
async def test_a_share_outside_zero_and_one_is_refused(share: float) -> None:
    with pytest.raises(ValueError, match="share"):
        ShareLimiter(limiter_for(10.0, FakeTime()), share)
