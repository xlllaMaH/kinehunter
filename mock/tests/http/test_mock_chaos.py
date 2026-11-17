import asyncio
import time
from collections.abc import Iterator
from email.utils import parsedate_to_datetime

import pytest
from fastapi.testclient import TestClient
from mock.config import Settings, get_settings
from mock.domain.catalog import Outcome, resolve
from mock.domain.ids import uuid_for
from mock.main import app
from mock.middleware.chaos import (
    CHAOS,
    Chaos,
    ChaosConfig,
    RetryAfterFormat,
    TokenBucket,
    make_bucket,
    retry_after_header,
    throttled,
)
from mock.middleware.stats import STATS
from pydantic import ValidationError

SETTINGS = Settings(seed=42, found_ratio=0.3, min_size=5_000, max_size=40_000, segment_bytes=8_000)


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    STATS.reset()
    CHAOS.reset()
    yield TestClient(app)
    CHAOS.reset()
    STATS.reset()
    app.dependency_overrides.clear()


def found_id() -> int:
    return next(i for i in range(100_000) if resolve(i, SETTINGS).outcome is Outcome.FOUND)


def storm(probability: float = 1.0, **kwargs: object) -> None:
    CHAOS.configure(ChaosConfig(rate_limit_probability=probability, **kwargs))  # type: ignore[arg-type]


def test_by_default_nothing_is_broken(client: TestClient) -> None:
    assert client.get(f"/{found_id()}/master.m3u8").status_code == 200


def test_every_kind_of_site_request_can_get_429(client: TestClient) -> None:
    video_id = found_id()
    uuid = uuid_for(SETTINGS.seed, video_id)
    storm()
    paths = [
        f"/{video_id}",
        f"/{video_id}/master.m3u8",
        f"/{uuid}/media.m3u8?quality=360",
        f"/{video_id}/seg/360/0.ts",
        "/99999999",  # даже несуществующий id: сбой раньше, чем мок решает судьбу запроса
    ]
    for path in paths:
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 429, path
        assert response.text == "Too Many Requests"


def test_retry_after_comes_in_seconds_by_default(client: TestClient) -> None:
    storm(retry_after_seconds=7)
    assert client.get("/1").headers["Retry-After"] == "7"


def test_retry_after_can_be_an_http_date_in_the_future(client: TestClient) -> None:
    storm(retry_after_format=RetryAfterFormat.HTTP_DATE, retry_after_seconds=30)
    value = client.get("/1").headers["Retry-After"]
    assert value.endswith(" GMT")
    wait = parsedate_to_datetime(value).timestamp() - time.time()
    assert 25 <= wait <= 31


def test_retry_after_can_be_left_out(client: TestClient) -> None:
    storm(retry_after_format=RetryAfterFormat.NONE)
    response = client.get("/1")
    assert response.status_code == 429
    assert "Retry-After" not in response.headers


def test_the_http_date_is_computed_from_the_given_moment() -> None:
    config = ChaosConfig(retry_after_format=RetryAfterFormat.HTTP_DATE, retry_after_seconds=60)
    header = retry_after_header(config, now=0)
    assert header == {"Retry-After": "Thu, 01 Jan 1970 00:01:00 GMT"}


def test_only_a_share_of_requests_fails_by_the_probability(client: TestClient) -> None:
    storm(0.5)
    statuses = [client.get("/99999999").status_code for _ in range(200)]
    failed = statuses.count(429)
    assert 70 <= failed <= 130
    assert set(statuses) == {404, 429}


def test_the_same_seed_gives_the_same_sequence(client: TestClient) -> None:
    storm(0.5)
    first = [client.get("/99999999").status_code for _ in range(30)]
    CHAOS.reset()
    storm(0.5)
    assert [client.get("/99999999").status_code for _ in range(30)] == first


def test_admin_and_health_are_never_broken(client: TestClient) -> None:
    storm()
    assert client.get("/_health").status_code == 200
    assert client.get("/_admin/stats").status_code == 200
    assert client.get(f"/_admin/expected/{found_id()}").status_code == 200


def test_a_429_is_counted_in_the_stats_with_its_status(client: TestClient) -> None:
    video_id = found_id()
    storm()
    client.get(f"/{video_id}/master.m3u8")
    snapshot = STATS.snapshot()
    assert snapshot["ids"][str(video_id)]["manifest"] == {"429": 1}  # type: ignore[index]


def test_reset_turns_the_chaos_off(client: TestClient) -> None:
    storm()
    assert client.post("/_admin/reset").status_code == 200
    assert CHAOS.config == ChaosConfig()
    assert client.get("/99999999").status_code == 404


@pytest.mark.parametrize("probability", [-0.1, 1.1])
def test_a_probability_outside_zero_and_one_is_refused(probability: float) -> None:
    with pytest.raises(ValidationError):
        ChaosConfig(rate_limit_probability=probability)


# --- 5xx (5.05) -----------------------------------------------------------------------------


def broken(probability: float = 1.0, **kwargs: object) -> None:
    CHAOS.configure(ChaosConfig(server_error_probability=probability, **kwargs))  # type: ignore[arg-type]


def test_server_errors_come_from_the_default_trio(client: TestClient) -> None:
    broken()
    responses = [client.get("/99999999") for _ in range(120)]
    assert {r.status_code for r in responses} == {500, 502, 503}
    assert all("Retry-After" not in r.headers for r in responses)
    assert {r.text for r in responses} == {
        "Internal Server Error",
        "Bad Gateway",
        "Service Unavailable",
    }


def test_the_set_of_statuses_can_be_narrowed(client: TestClient) -> None:
    broken(server_error_statuses=[503])
    assert {client.get("/99999999").status_code for _ in range(20)} == {503}


def test_the_probability_of_5xx_is_a_share_of_requests(client: TestClient) -> None:
    broken(0.3)
    statuses = [client.get("/99999999").status_code for _ in range(300)]
    failed = sum(s >= 500 for s in statuses)
    assert 60 <= failed <= 120
    assert set(statuses) <= {404, 500, 502, 503}


def test_429_and_5xx_can_work_together_and_429_is_checked_first(client: TestClient) -> None:
    CHAOS.configure(ChaosConfig(rate_limit_probability=0.4, server_error_probability=1.0))
    statuses = [client.get("/99999999").status_code for _ in range(200)]
    assert 429 in statuses
    assert set(statuses) <= {429, 500, 502, 503}  # 404 не бывает: 5xx сработал бы всегда
    assert 50 <= statuses.count(429) <= 110


def test_a_5xx_is_counted_in_the_stats_and_exempt_paths_stay_healthy(client: TestClient) -> None:
    video_id = found_id()
    broken(server_error_statuses=[502])
    client.get(f"/{video_id}/master.m3u8")
    assert STATS.snapshot()["ids"][str(video_id)]["manifest"] == {"502": 1}  # type: ignore[index]
    assert client.get("/_health").status_code == 200
    assert client.get("/_admin/stats").status_code == 200


@pytest.mark.parametrize("statuses", [[], [404], [600], [500, 429]])
def test_wrong_5xx_statuses_are_refused(statuses: list[int]) -> None:
    with pytest.raises(ValidationError):
        ChaosConfig(server_error_statuses=statuses)


def test_a_probability_of_5xx_outside_zero_and_one_is_refused() -> None:
    with pytest.raises(ValidationError):
        ChaosConfig(server_error_probability=1.5)


# --- задержки (5.06) ------------------------------------------------------------------------


def timed_get(client: TestClient, path: str) -> tuple[float, object]:
    started = time.monotonic()
    response = client.get(path)
    return time.monotonic() - started, response


def test_a_delayed_answer_waits_within_the_range_and_stays_correct(client: TestClient) -> None:
    video_id = found_id()
    plain = client.get(f"/{video_id}/master.m3u8")
    CHAOS.configure(ChaosConfig(delay_probability=1, delay_min_ms=200, delay_max_ms=300))
    elapsed, response = timed_get(client, f"/{video_id}/master.m3u8")
    assert 0.15 <= elapsed <= 1.0  # таймер Windows ~15 мс: запас снизу
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert response.text == plain.text  # type: ignore[attr-defined]


def test_a_delay_also_comes_before_a_fault(client: TestClient) -> None:
    CHAOS.configure(
        ChaosConfig(
            delay_probability=1,
            delay_min_ms=150,
            delay_max_ms=150,
            rate_limit_probability=1,
        )
    )
    elapsed, response = timed_get(client, "/1")
    assert elapsed >= 0.1
    assert response.status_code == 429  # type: ignore[attr-defined]


def test_without_the_probability_there_is_no_delay(client: TestClient) -> None:
    CHAOS.configure(ChaosConfig(delay_probability=0, delay_min_ms=900, delay_max_ms=900))
    assert timed_get(client, "/99999999")[0] < 0.5


def test_a_slow_body_arrives_whole_but_takes_the_time_of_its_size(client: TestClient) -> None:
    video_id = found_id()
    path = f"/{video_id}/seg/360/0.ts"
    plain = client.get(path)
    assert plain.status_code == 200
    size = len(plain.content)
    assert size > 4000  # на скорости 20 КБ/с тело в 4+ КБ идёт заметно дольше обычного
    CHAOS.configure(ChaosConfig(slow_body_probability=1, slow_body_bytes_per_s=20_000))
    elapsed, response = timed_get(client, path)
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert response.content == plain.content  # type: ignore[attr-defined]
    assert elapsed >= size / 20_000 * 0.7


def test_a_fault_is_never_slowed_and_slowness_does_not_hide_the_status(client: TestClient) -> None:
    CHAOS.configure(
        ChaosConfig(slow_body_probability=1, slow_body_bytes_per_s=1, server_error_probability=1)
    )
    elapsed, response = timed_get(client, "/1")
    assert response.status_code in {500, 502, 503}  # type: ignore[attr-defined]
    assert elapsed < 0.5


def test_a_body_that_fits_one_chunk_is_not_cut() -> None:
    sent: list[dict[str, object]] = []

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    async def run() -> None:
        slow = throttled(send, 100_000)  # type: ignore[arg-type]
        await slow({"type": "http.response.start", "status": 200, "headers": []})
        await slow({"type": "http.response.body", "body": b"tiny"})

    asyncio.run(run())
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]
    assert sent[1]["body"] == b"tiny"


def test_slow_chunks_keep_more_body_flags_right() -> None:
    sent: list[dict[str, object]] = []

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    async def run() -> None:
        slow = throttled(send, 1_000_000)  # type: ignore[arg-type]
        await slow({"type": "http.response.body", "body": b"x" * 120_000})

    asyncio.run(run())
    assert b"".join(m["body"] for m in sent) == b"x" * 120_000  # type: ignore[misc]
    assert [m["more_body"] for m in sent][:-1] == [True] * (len(sent) - 1)
    assert sent[-1]["more_body"] is False


def test_the_delay_range_must_be_ordered_and_bounded() -> None:
    with pytest.raises(ValidationError):
        ChaosConfig(delay_min_ms=500, delay_max_ms=100)
    with pytest.raises(ValidationError):
        ChaosConfig(delay_max_ms=61_000)
    with pytest.raises(ValidationError):
        ChaosConfig(slow_body_bytes_per_s=0)


# --- обрывы и игнорирование Range (5.07) ----------------------------------------------------


def segment_path(video_id: int | None = None) -> str:
    return f"/{video_id or found_id()}/seg/360/0.ts"


def test_a_server_that_ignores_range_answers_200_with_the_whole_body(client: TestClient) -> None:
    path = segment_path()
    full = client.get(path).content
    assert client.get(path, headers={"Range": "bytes=10-19"}).status_code == 206
    CHAOS.configure(ChaosConfig(ignore_range_probability=1))
    response = client.get(path, headers={"Range": "bytes=10-19"})
    assert response.status_code == 200
    assert response.content == full
    assert "Content-Range" not in response.headers


def test_ignoring_range_hits_only_a_share_of_requests(client: TestClient) -> None:
    path = segment_path()
    CHAOS.configure(ChaosConfig(ignore_range_probability=0.5))
    statuses = [client.get(path, headers={"Range": "bytes=0-9"}).status_code for _ in range(100)]
    assert set(statuses) == {200, 206}
    assert 25 <= statuses.count(200) <= 75


async def raw_get(path: str) -> list[dict[str, object]]:
    """Запрос прямо к ASGI-приложению: видно сообщения, которые ушли бы клиенту."""
    sent: list[dict[str, object]] = []

    asked = False

    async def receive() -> dict[str, object]:
        nonlocal asked
        if not asked:  # первый вызов отдаёт запрос, дальше клиент «молчит», а не «отключился»
            asked = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: dict[str, object]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("test", 1),
        "server": ("test", 80),
    }
    await app(scope, receive, send)  # type: ignore[arg-type]
    return sent


def test_a_truncated_body_never_completes_and_is_shorter_than_declared(client: TestClient) -> None:
    path = segment_path()
    declared = len(client.get(path).content)
    CHAOS.configure(ChaosConfig(truncate_probability=1))
    sent = asyncio.run(raw_get(path))
    start, bodies = sent[0], sent[1:]
    assert start["status"] == 200
    got = sum(len(m["body"]) for m in bodies)  # type: ignore[arg-type]
    assert 0.1 * declared - 1 <= got <= 0.9 * declared + 1
    assert got < declared
    assert all(m["more_body"] is True for m in bodies)  # ответ так и не завершён


def test_the_cut_point_differs_between_requests_but_stays_within_bounds(
    client: TestClient,
) -> None:
    path = segment_path()
    declared = len(client.get(path).content)
    CHAOS.configure(ChaosConfig(truncate_probability=1))
    sizes = {
        sum(len(m["body"]) for m in asyncio.run(raw_get(path))[1:])  # type: ignore[arg-type]
        for _ in range(12)
    }
    assert len(sizes) > 3
    assert all(0 < s < declared for s in sizes)


def test_responses_without_a_length_are_not_cut(client: TestClient) -> None:
    CHAOS.configure(ChaosConfig(truncate_probability=1))
    sent = asyncio.run(raw_get("/_health"))  # служебная ручка вне сбоев
    assert sent[-1].get("more_body", False) is False
    page = asyncio.run(
        raw_get("/99999999")
    )  # 404 с телом из нескольких байт тоже целый или короткий
    assert page[0]["status"] == 404


def test_truncation_off_by_default_leaves_segments_whole(client: TestClient) -> None:
    path = segment_path()
    sent = asyncio.run(raw_get(path))
    assert sent[-1]["more_body"] is False
    declared = int(dict(sent[0]["headers"])[b"content-length"])  # type: ignore[call-overload]
    assert sum(len(m["body"]) for m in sent[1:]) == declared  # type: ignore[arg-type]


def test_the_new_probabilities_are_bounded() -> None:
    for name in ("truncate_probability", "ignore_range_probability"):
        with pytest.raises(ValidationError):
            ChaosConfig(**{name: 1.2})
        with pytest.raises(ValidationError):
            ChaosConfig(**{name: -0.5})


# --- общий лимит RPS (5.08) -----------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_the_bucket_lets_a_burst_through_then_refills_by_the_rate() -> None:
    clock = FakeClock()
    bucket = TokenBucket(10, 5, clock)
    assert [bucket.take() for _ in range(7)] == [True] * 5 + [False] * 2
    clock.now += 0.25  # 2,5 токена
    assert [bucket.take() for _ in range(3)] == [True, True, False]
    clock.now += 100  # запас не больше ёмкости
    assert sum(bucket.take() for _ in range(20)) == 5


def test_the_burst_defaults_to_the_rate_and_can_be_set() -> None:
    clock = FakeClock()
    assert make_bucket(ChaosConfig(), clock) is None
    assert make_bucket(ChaosConfig(rps_limit=0.2), clock) is not None
    default = make_bucket(ChaosConfig(rps_limit=7.5), clock)
    assert sum(default.take() for _ in range(20)) == 8  # type: ignore[union-attr]
    custom = make_bucket(ChaosConfig(rps_limit=7.5, rps_burst=2), clock)
    assert sum(custom.take() for _ in range(20)) == 2  # type: ignore[union-attr]


def test_chaos_limits_by_the_clock_and_the_limit_comes_first() -> None:
    clock = FakeClock()
    chaos = Chaos(clock=clock)
    chaos.configure(
        ChaosConfig(rps_limit=4, delay_probability=1, delay_min_ms=900, delay_max_ms=900)
    )
    plans = [chaos.roll() for _ in range(6)]
    assert [p.fault is None for p in plans] == [True] * 4 + [False] * 2
    limited = plans[-1]
    assert limited.fault.status == 429  # type: ignore[union-attr]
    assert limited.delay_s == 0  # отказ по лимиту приходит сразу, без задержки
    assert plans[0].delay_s == 0.9
    clock.now += 1
    assert chaos.roll().fault is None


def test_changing_the_config_fills_a_new_bucket_and_reset_removes_it() -> None:
    clock = FakeClock()
    chaos = Chaos(clock=clock)
    chaos.configure(ChaosConfig(rps_limit=1))
    assert chaos.roll().fault is None
    assert chaos.roll().fault is not None
    chaos.configure(ChaosConfig(rps_limit=1))
    assert chaos.roll().fault is None
    chaos.reset()
    assert all(chaos.roll().fault is None for _ in range(20))


def test_over_the_limit_over_http_gives_429_with_retry_after(client: TestClient) -> None:
    CHAOS.configure(ChaosConfig(rps_limit=5, retry_after_seconds=3))
    responses = [client.get("/99999999") for _ in range(40)]
    statuses = [r.status_code for r in responses]
    assert statuses[:5] == [404] * 5  # запас ведра
    assert statuses.count(429) >= 20  # 40 запросов быстрее, чем набегают токены
    assert all(r.headers["Retry-After"] == "3" for r in responses if r.status_code == 429)


def test_the_limit_does_not_touch_admin_and_health(client: TestClient) -> None:
    CHAOS.configure(ChaosConfig(rps_limit=1, rps_burst=1))
    client.get("/99999999")
    assert client.get("/99999999").status_code == 429
    assert all(client.get("/_health").status_code == 200 for _ in range(10))
    assert client.get("/_admin/stats").status_code == 200


def test_the_limit_counts_in_the_stats(client: TestClient) -> None:
    video_id = found_id()
    CHAOS.configure(ChaosConfig(rps_limit=1, rps_burst=1))
    client.get(f"/{video_id}/master.m3u8")
    client.get(f"/{video_id}/master.m3u8")
    manifest = STATS.snapshot()["ids"][str(video_id)]["manifest"]  # type: ignore[index]
    assert manifest == {"200": 1, "429": 1}


def test_a_negative_limit_or_a_zero_burst_is_refused() -> None:
    with pytest.raises(ValidationError):
        ChaosConfig(rps_limit=-1)
    with pytest.raises(ValidationError):
        ChaosConfig(rps_burst=0)
